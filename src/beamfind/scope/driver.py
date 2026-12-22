"""The scope equipment class, ``ScopeDriver`` (Design 6).

Built on Plan 1 Redux's names, as merged: ``beamfind.instruments.base.ModelRow``
(``idn_maker``, ``idn_model``, ``pid``, ``name_seen``, ``bench_checked``; frozen,
subclassed here as ``ScopeModelRow``), ``Identity`` (``row``, ``serial``,
``firmware``), the driver's table ``Driver.models`` (a tuple of rows, looked up with
``row_for``, ``rows_for_pid`` and ``pids``), ``Driver.vid``, the classmethods
``parse_firmware`` and ``untested``, ``row_problem``, ``check_identity``, and the
untested notice's ``family_label``, ``checked_text`` and ``untested_sentence``.

``ScopeDriver`` names no model, so the loader never loads it alone: a family, such
as Tek's MSO/DPO2000, subclasses it, names its model, gives its model table (one
``ScopeModelRow`` per model) and its ``capabilities`` (``ScopeCapabilities``), and
implements the hooks.

- **Hooks** are plain sync methods. Those that talk to the scope take the
  ``SequenceContext`` first. The required ones are abstract. Each optional one is
  paired with a capability flag (``supports``) and by default raises
  ``Unsupported``: the class checks the flag and never calls an absent hook, and a
  flag that says a hook is there needs the family's own.
- **Read-backs never guess.** A hook returns None (or ``"unknown"``) for a reply in
  none of the family's known forms: "not read". Where a wait loop reads the run
  state, the trigger state or the acquisition counter (``poll_running``,
  ``poll_trigger_state``, ``poll_acquisition_counter``), such a reply is ambiguous
  I/O instead: the class poisons the transport, so nothing more is sent before
  recovery.
- **Never clear.** A USBTMC clear sent while the MSO2024B was busy hung its USB link
  until a power cycle (bench), so the class refuses a family whose capabilities say
  a clear is safe while busy, and one that would poll the status byte (READ_STB is
  a class control request too). Whatever a hook asks, the App wraps the transport
  a scope unit's worker uses so that neither request reaches the device
  (``NoClassRequests``); a family's own ``open_transport`` must return a
  UsbtmcTransport over the real node's port, or the unit fails closed. A scope has
  no outputs, so its quarantine ends by re-enumeration (the worker's quarantine
  incident).
- **Services.** The App attaches the driver's ``DriverServices`` once as it starts
  (``attach``); until then ``services`` refuses, so nothing reaches the leases, the
  stimulus stamps or the background schedule without them. A scope whose attach
  failed takes no call but bench_safe's (``App.unattached``).
- **Rules.** ``check_class`` holds the class's rules. ``ScopeDriver`` is an
  equipment class, so ``check_driver`` runs them after a family's own; and since a
  check that changes a class is refused, no layer can undo what they accepted.
- **Sequences.** Every scope tool runs its sequence through ``sequence_call``
  (``in_sequence`` on the worker's thread), reading and writing alike: it starts
  with ``HEADer OFF`` (Design 9), inside ``ctx.framing()`` so it is no write and
  leaves no lease, and a writing call's runs inside ``write_sequence``, so
  ``begin_write`` sees every scope write sequence first.
- **Taken back.** While the leases hold a takeover of the unit (the user's, or
  the lease file set aside at start-up), no write reaches it until the user
  approves ``bench_reclaim``: ``begin_write`` refuses a write sequence before any
  I/O, and ``before_write`` refuses each write as it goes (a read's
  ``waveform_read`` ``DATa`` settings, a direct set), before any save. Reads go
  on, with the connection's set-up and the sequence's ``HEADer OFF``, which
  frame them and change nothing of the user's setup. The call's ``arm_permit`` stands on the
  driver for the sequence's length (``arm_permit``), for ``begin_write`` to read
  (Task 22); ``command_set`` never passes through it, so it never has one.
- **The save before the first change** (Design 8). The one rule: the setup is
  kept once a lease, immediately before the first write actually sent. The
  worker calls ``before_write`` for each write of the caller's, rendered and
  about to go (a hook's, a direct set's, ``waveform_read``'s ``DATa`` settings
  inside a read), so a call that sends no write keeps nothing: an empty change,
  a value refused in its checks or in rendering, any refusal before a write, a
  cancellation. What a framing sends and connection set-up (``HEADer OFF``,
  ``panel_release``) never reach it: they change nothing of the user's setup.
  ``before_write`` checks the call's cancellation first, before any shortcut,
  and again after the save (``SET?`` takes seconds), so no write the caller
  asked for goes once a cancellation is known; a clean-up's put-backs still go,
  though never to a scope taken back. A save made before the cancel was known is kept: it
  is still the setup before the lease's first change. The setups go to the
  unit's ``SetupStore`` (``setups``).
- **A restore** (``setup_restore``) refuses before any I/O a setup the family's
  ``learn_check`` refuses, or one kept from another unit, model or firmware. In
  its sequence it reads the setup once and keeps it as "asked for" (what the
  restore replaces, for a possible replay), then, as the lease's first write, as its
  automatic save from the same text, before ``setup_send``; it reports the
  settings status's readers read before and after.
- **A pending arm** (Task 22). ``<unit>_arm`` leaves a Sample Single waiting for its
  trigger and records a ``PendingArm`` (``pending_arm``), one per unit;
  ``<unit>_fetch`` takes its record. Until a fetch or the exact cancel
  (``<unit>_configure`` with ``{"run": false}`` alone) ends it, ``begin_write``
  refuses every write sequence without an arm permit. ``end_arm`` ends it, with no
  I/O; ``<unit>_status`` shows it (``ArmView``), and why it is lost, if it is.
- **The class's own methods** (``attach``, ``supports``, the polls,
  ``before_write``, the sequence wrapper, status, configure, capture, the arm and
  fetch, the screenshot and the setup tools) are the class's policy: a family
  doesn't override them.
"""

import dataclasses
import inspect
import itertools
import logging
import math
import re
import threading
import time
from abc import ABCMeta, abstractmethod
from annotationlib import Format
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from types import FunctionType, MappingProxyType
from typing import ClassVar, Literal, get_args

import anyio
from pydantic import BaseModel, Field, PrivateAttr, field_serializer

from beamfind.catalog.model import Form
from beamfind.config import UnitConfig
from beamfind.effects import Effect
from beamfind.instruments.base import (
    CallContext,
    Driver,
    DriverServices,
    Identity,
    ModelRow,
    ToolError,
    ToolInput,
    ToolResult,
    equipment_class,
    tool,
)
from beamfind.journal import public_id
from beamfind.numbers import Sentinel
from beamfind.scope.capture import (
    ARM_KEPT,
    ARM_UNPUBLISHED,
    COUNT_SETTLE_S,
    LEASE_ENDED,
    MAX_SECONDS,
    MAY_BE_ARMED,
    RECONNECTED,
    ArmIn,
    ArmOut,
    CaptureIn,
    CaptureOut,
    FetchIn,
    arm_new,
    capture_new,
    capture_on_screen,
    fetch_new,
)
from beamfind.scope.captures import CaptureStore
from beamfind.scope.configure import (
    LOGIC_NOTE,
    ConfigureIn,
    ConfigureOut,
    Setting,
    _per_record,
    apply_changes,
    check_request,
)
from beamfind.scope.setups import (
    SetupReason,
    SetupRecord,
    SetupStore,
    SetupUncertain,
)
from beamfind.scope.types import (
    TRIGGER_STATES,
    AcquisitionChange,
    AcquisitionSettings,
    Channel,
    ChannelChange,
    ChannelSettings,
    DigitalSamples,
    DigitalSettings,
    LearnCheck,
    Line,
    LineSettings,
    LogicChange,
    LogicSettings,
    RawDigital,
    RawWaveform,
    ScreenImage,
    Source,
    Timebase,
    TimebaseChange,
    TriggerChange,
    TriggerSettings,
    TriggerState,
)
from beamfind.scope.watch import ArmView, PendingArm, start_watch
from beamfind.scope.waveform import Waveform
from beamfind.stores import StoreRefused
from beamfind.transports.base import AmbiguousIO, ContractViolation
from beamfind.transports.usbtmc import StbMode
from beamfind.workers import (
    IDN_ENTRY,
    PROBE,
    TAKEN_BACK,
    TREATED_AS_TAKEN_BACK,
    Health,
    Refused,
    SequenceContext,
)

log = logging.getLogger(__name__)

PanelLock = Literal["locked", "unlocked", "unknown"]
StopAfter = Literal["sequence", "runstop"]
# Which call a sequence's writes belong to, for the arm guard in begin_write (Task
# 22): scope_configure's cancel, the arm's own fetch, the screenshot and the
# lease-end clean-up.
ArmPermit = Literal["cancel", "fetch", "screenshot", "cleanup"]
ARM_PERMITS: tuple[str, ...] = get_args(ArmPermit)
# Builder's number: a sequence that reads the setup (SET?: 3.22 s on the bench,
# its read deadline 15 s) and stores it.
SETUP_SEQUENCE_S = 30.0
# Allow for a full set of channel readings on a four-channel model.
STATUS_SEQUENCE_S = 30.0
# Allow for both sets of readings, SET? and the send with its identity wait.
# The 48 additional line readings on each side get another status window.
ANALOG_RESTORE_S = 60.0
RESTORE_SEQUENCE_S = ANALOG_RESTORE_S + STATUS_SEQUENCE_S
# A setting the read-back couldn't read, in a restore's report.
NOT_READ = "not read"
# A setting that has no value as read, such as an edge trigger's level on a
# source without an adjustable level (LINE), in a restore's report.
DOESNT_APPLY = "doesn't apply"


class Unsupported(Exception):
    """An optional hook the family doesn't have; its capability flag says so."""


def _real(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _whole(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _ascending(values: tuple) -> bool:
    return all(a < b for a, b in itertools.pairwise(values))


@dataclass(frozen=True, kw_only=True)
class ScopeModelRow(ModelRow):
    """A row of a scope family's model table: ``ModelRow``'s fields, then the
    model's analog channels, its bandwidth in Hz, its nominal record lengths in
    points (ascending), its digital channels (0 for none) and its seconds per
    division as (fastest, slowest). The scope's own read-back decides what the
    table can't, such as which time/div settings a model really takes."""

    analog_channels: int
    bandwidth_hz: float
    record_lengths: tuple[int, ...]
    digital_channels: int = 0
    seconds_per_div: tuple[float, float]

    def __post_init__(self) -> None:
        if not (_whole(self.analog_channels) and self.analog_channels >= 1):
            raise ValueError(
                f"analog_channels must be a whole number of at least 1, not"
                f" {self.analog_channels!r}"
            )
        if not (_real(self.bandwidth_hz) and self.bandwidth_hz > 0):
            raise ValueError(
                f"bandwidth_hz must be a frequency above 0, not {self.bandwidth_hz!r}"
            )
        object.__setattr__(self, "bandwidth_hz", float(self.bandwidth_hz))
        lengths = self.record_lengths
        if not (
            isinstance(lengths, tuple)
            and lengths
            and all(_whole(n) and n > 0 for n in lengths)
            and _ascending(lengths)
        ):
            raise ValueError(
                "record_lengths must be a tuple of point counts above 0, ascending,"
                f" not {lengths!r}"
            )
        if not (_whole(self.digital_channels) and self.digital_channels >= 0):
            raise ValueError(
                f"digital_channels must be a whole number, not negative, not"
                f" {self.digital_channels!r}"
            )
        span = self.seconds_per_div
        if not (
            isinstance(span, tuple)
            and len(span) == 2
            and all(_real(s) and s > 0 for s in span)
            and span[0] <= span[1]
        ):
            raise ValueError(
                "seconds_per_div must be (fastest, slowest), both above 0, not"
                f" {span!r}"
            )
        object.__setattr__(self, "seconds_per_div", (float(span[0]), float(span[1])))

    def source_number(self, source: Source) -> int | None:
        """A physical input on this model. The collection has no single number."""
        if source in get_args(Channel):
            n = int(source[2:])
            return n if n <= self.analog_channels else None
        if source in get_args(Line):
            n = int(source[1:])
            return n if n < self.digital_channels else None
        return None


# What each choice-valued capability may be.
_CHOICES: dict[str, tuple[str, ...]] = {
    "header_mode": ("off_command", "none"),
    "error_model": ("queue", "esr_only", "status_per_command", "none"),
    "single_style": ("stopafter_sequence", "single_command"),
    "done_check": ("acq_state", "trigger_status"),
    "preamble_kind": ("tek_wfmoutpre", "ieee_preamble"),
    "probe_convention": ("gain", "attenuation"),
    "panel_lock": ("query_and_release", "unknown"),
}
_FLAGS = (
    "clear_safe_when_busy",
    "acq_counter",
    "counter_resets_on_single",
    "force_needs_ready",
    "record_length_actual_differs",
    "supports_setups",
    "supports_screenshots",
)


@dataclass(frozen=True)
class ScopeCapabilities:
    """What a scope family can and can't do: data, never a brand.

    - ``clear_safe_when_busy``: whether a USBTMC clear is safe while the scope is
      busy. The class requires False: it never clears a scope.
    - ``header_mode``: how replies' headers are turned off (``"off_command"``, the
      Tek's ``HEADer OFF``), or ``"none"`` for a family whose replies carry none.
    - ``error_model``: how errors are read: a queue, the event status register
      only, a status after each command, or ``"none"`` (``read_errors`` absent).
    - ``single_style``: how a single acquisition is armed: Tek's stop-after-sequence
      then run, or one single command.
    - ``done_check``: how a finished single shows: the acquisition state reads
      stopped (``"acq_state"``), or the trigger status does (``"trigger_status"``).
    - ``acq_counter``: whether the scope counts acquisitions (Tek's ``NUMACq``);
      without one, ``done_check`` must be ``"trigger_status"``.
    - ``counter_resets_on_single``: whether a single resets that count first.
    - ``force_needs_ready``: whether a forced trigger needs the trigger ready.
    - ``preamble_kind``: the waveform preamble's layout.
    - ``probe_convention``: whether the scope gives a probe's gain (output over
      input: a 10× probe is 0.1) or its attenuation (10).
    - ``record_length_actual_differs``: whether the record acquired can differ from
      the length set.
    - ``max_points_per_read``: the most points one transfer may carry, or None for
      no limit.
    - ``panel_lock``: whether the panel lock can be read and released
      (``"query_and_release"``; ``panel_release`` absent otherwise).
    - ``sentinels``: the family's sentinel values and what each means, for
      ``parse_nr3``.
    - ``offset_ranges``: (largest V/div, offset limit in V) pairs at the probe tip
      with a 1× probe, ascending by V/div; the last may be unbounded (``math.inf``).
    - ``average_counts``: the average counts the family takes, ascending.
    - ``bw_limits``: the family's bandwidth limit words, such as ``"20mhz"`` and
      ``"full"``.
    - ``supports_setups``, ``supports_screenshots``: whether the setup hooks and
      ``screen_image`` are present.
    """

    clear_safe_when_busy: bool
    header_mode: Literal["off_command", "none"]
    error_model: Literal["queue", "esr_only", "status_per_command", "none"]
    single_style: Literal["stopafter_sequence", "single_command"]
    done_check: Literal["acq_state", "trigger_status"]
    acq_counter: bool
    counter_resets_on_single: bool
    force_needs_ready: bool
    preamble_kind: Literal["tek_wfmoutpre", "ieee_preamble"]
    probe_convention: Literal["gain", "attenuation"]
    record_length_actual_differs: bool
    max_points_per_read: int | None
    panel_lock: Literal["query_and_release", "unknown"]
    sentinels: Mapping[float, str]
    offset_ranges: tuple[tuple[float, float], ...]
    average_counts: tuple[int, ...]
    bw_limits: tuple[str, ...]
    supports_setups: bool
    supports_screenshots: bool

    def __post_init__(self) -> None:
        for name in _FLAGS:
            if not isinstance(getattr(self, name), bool):
                raise TypeError(
                    f"{name} must be True or False, not {getattr(self, name)!r}"
                )
        for name, choices in _CHOICES.items():
            if getattr(self, name) not in choices:
                raise ValueError(
                    f"{name} must be one of {', '.join(map(repr, choices))}, not"
                    f" {getattr(self, name)!r}"
                )
        most = self.max_points_per_read
        if most is not None and not (_whole(most) and most > 0):
            raise ValueError(
                f"max_points_per_read must be a whole number above 0, or None, not"
                f" {most!r}"
            )
        if not isinstance(self.sentinels, Mapping):
            raise TypeError(f"sentinels must be a mapping, not {self.sentinels!r}")
        # Copied once, and only the copy is checked and kept: the keys as given,
        # so parse_nr3 compares against them exactly.
        table = dict(self.sentinels)
        try:
            for value, meaning in table.items():
                Sentinel(value, meaning)  # checks the entry
        except (TypeError, ValueError) as e:
            raise ValueError(f"sentinels: {e}") from None
        object.__setattr__(self, "sentinels", MappingProxyType(table))
        self._check_offset_ranges()
        counts = self.average_counts
        if not (
            isinstance(counts, tuple)
            and all(_whole(n) and n >= 2 for n in counts)
            and _ascending(counts)
        ):
            raise ValueError(
                "average_counts must be a tuple of whole numbers of at least 2,"
                f" ascending, not {counts!r}"
            )
        limits = self.bw_limits
        if not (
            isinstance(limits, tuple)
            and all(isinstance(w, str) and w.strip() for w in limits)
            and len(set(limits)) == len(limits)
        ):
            raise ValueError(
                f"bw_limits must be a tuple of distinct words, not {limits!r}"
            )

    def offset_limit(self, input_scale: Fraction | None) -> Fraction | None:
        """Maximum absolute offset at the scope input for this V/div.
        Without a scale only the largest limit can rule out an offset.
        Compare the decimal boundaries exactly, including an upper endpoint
        in its own band (Tek Prog 2-102)."""
        if input_scale is None:
            return Fraction(str(max(limit for _, limit in self.offset_ranges)))
        for top, limit in self.offset_ranges:
            if math.isinf(top) or input_scale <= Fraction(str(top)):
                return Fraction(str(limit))
        return None

    def _check_offset_ranges(self) -> None:
        ranges = self.offset_ranges
        if not (
            isinstance(ranges, tuple)
            and ranges
            and all(
                isinstance(pair, tuple)
                and len(pair) == 2
                and isinstance(pair[0], (int, float))
                and not isinstance(pair[0], bool)
                and pair[0] > 0
                and _real(pair[1])
                and pair[1] > 0
                for pair in ranges
            )
            and _ascending(tuple(pair[0] for pair in ranges))
        ):
            raise ValueError(
                "offset_ranges must be a non-empty tuple of (largest V/div, offset"
                " limit in V) pairs, both above 0, the limit finite, ascending by"
                f" V/div, not {ranges!r}"
            )


# Each optional hook, with the flag that says the family has it.
_OPTIONAL: dict[str, tuple[str, Callable[[ScopeCapabilities], bool]]] = {
    "read_errors": ('error_model != "none"', lambda c: c.error_model != "none"),
    "panel_release": (
        'panel_lock == "query_and_release"',
        lambda c: c.panel_lock == "query_and_release",
    ),
    "acquisition_counter": ("acq_counter", lambda c: c.acq_counter),
    "record_triggered": ("not acq_counter", lambda c: not c.acq_counter),
    "setup_text": ("supports_setups", lambda c: c.supports_setups),
    "learn_check": ("supports_setups", lambda c: c.supports_setups),
    "setup_send": ("supports_setups", lambda c: c.supports_setups),
    "screen_image": ("supports_screenshots", lambda c: c.supports_screenshots),
}
# The optional hooks a family whose flag says so must implement, with why where
# it isn't plain.
_NEEDED: dict[str, str] = {
    "read_errors": "",
    "panel_release": "",
    "acquisition_counter": "",
    "record_triggered": (
        ", and a stop at the panel shows the same trigger status as a finished Single"
    ),
    "setup_text": "",
    "learn_check": "",
    "setup_send": "",
    "screen_image": "",
}
# Each hook, with the parameters after self its signature must take: positional,
# then keyword.
_SCOPE_HOOKS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "read_errors": (("ctx",), ()),
    "panel_lock_state": (("ctx",), ()),
    "panel_release": (("ctx",), ()),
    "channel_get": (("ctx", "ch"), ()),
    "channel_set": (("ctx", "ch", "change"), ()),
    "scale_for_offset": (("rendered",), ()),
    "probe_ratio_settable": (("ctx", "ch"), ()),
    "require_probe_ratio": (("ctx", "ch"), ()),
    "level_channel": (("ctx",), ()),
    "timebase_get": (("ctx",), ()),
    "timebase_set": (("ctx", "change"), ()),
    "trigger_get": (("ctx",), ()),
    "trigger_set": (("ctx", "change"), ()),
    "trigger_state": (("ctx",), ()),
    "force_trigger": (("ctx",), ()),
    "acquisition_get": (("ctx",), ()),
    "acquisition_set": (("ctx", "change"), ()),
    "run": (("ctx",), ()),
    "stop": (("ctx",), ()),
    "arm_single": (("ctx",), ()),
    "running": (("ctx",), ()),
    "stop_after": (("ctx",), ()),
    "acquisition_counter": (("ctx",), ()),
    "record_triggered": (("ctx",), ()),
    "channel_on": (("ctx", "ch"), ()),
    "waveform_read": (("ctx", "ch"), ("width",)),
    "to_waveform": (("raw",), ()),
    "setup_text": (("ctx",), ()),
    "learn_check": (("text",), ()),
    "setup_send": (("ctx", "body"), ()),
    "screen_image": (("ctx",), ()),
    "outputs_inventory": ((), ()),
}
# The class's own methods: its policy, which a family doesn't override.
_CLASS_LAYER = (
    "attach",
    "services",
    "supports",
    "_poll_read",
    "poll_running",
    "poll_trigger_state",
    "poll_acquisition_counter",
    "begin_write",
    "_armed",
    "before_write",
    "_observe_stop",
    "_prepare_write",
    "arm_permit",
    "pending_arm",
    "end_arm",
    "_set_arm",
    "leave_arm_notice",
    "_take_arm_notice",
    "record_lease_stop",
    "_arm_lost",
    "_put_back",
    "_start_watch",
    "setups",
    "sequence_call",
    "in_sequence",
    "snapshot",
    "status",
    "configure",
    "capture",
    "arm",
    "fetch",
    "screenshot",
    "_channels_check",
    "change_line",
    "_prune",
    "setup_snapshot",
    "setup_list",
    "setup_restore",
)


def unchanged(ctx: SequenceContext) -> str:
    """What a write's refusal says it changed: nothing, or, once a write of the
    call's may have gone (``ctx.wrote``), nothing further."""
    if ctx.wrote:
        return "no further setting was changed; this call's earlier settings were sent"
    return "no setting was changed"


# The stop record's evidence: what each event the driver can observe establishes
# about "an acquisition has completed since". ScopeDriver keeps two watches, each
# a _Since: the stop record's (since Beamfind stopped an unfinished Single; while
# it stands, an on-screen fetch carries the stopped warning) and the restore's
# (since a restore that may have left channels out of the record; while it
# stands, those channels are refused). A watch holds the counts NUMACq can read
# if nothing has completed since its event. A settled count outside them ends it.
#
# Bench facts (SIM_ASSUMPTIONS, settled): stopped, a change of mode, V/div,
# time/div, channel-on or trigger mode zeroes NUMACq a moment after the write; a
# restore keeps the count; a stop in READY gives 0, with data that isn't the
# previous record; the count settles after a short lag (COUNT_SETTLE_S).
#
# - Beamfind's stop of a running Single (run state read running and sequence
#   just before the STOP, stopped after it). Establishes: a stop record on this
#   connection, the Single's counts left (Sample: 0; Average of n: 0 to n-1)
#   from each source: the SET? save just before the STOP (fields by name), the
#   targets configure reads before its acquisition writes and after STOP,
#   the capture's armed target, a Sample reset seen; their union
#   if several. Doesn't: any count with no source (the first settled read is
#   then the reference); any read before COUNT_SETTLE_S after the STOP, nor the
#   reply that crosses it. A stop not confirmed (unread or still running)
#   records nothing. The bench hasn't settled whether changing mode or NUMAVG
#   restarts a running Single. The old count can survive the writes, so
#   neither target alone proves completion. A stale source in the union can
#   only keep the watch longer.
# - The lease-end clean-up's STOP of an arm's Single the watch didn't see done
#   (or saw start again), nothing read (Design 5.4). Establishes: a stop record
#   on this connection from the STOP's send, based on the Sample reset
#   scope_arm verified. Let STOP settle before putting back the trigger mode. The
#   panel can have changed to Average. Only a count reaching the target read
#   with it (1 in Sample, NUMAVG in Average) proves completion until a zero
#   read after both the STOP and put-back settle establishes a baseline. Then
#   any later positive count proves completion. The transfer still requires
#   every count to agree.
#   Safe unread: a scope that ignored STOP still reads running, so an on-screen fetch
#   refuses. Doesn't: a clean-up with no STOP, nor an arm from an earlier
#   connection (no source here, so a record could never end: nothing).
# - Beamfind's put-back of the arm's trigger mode, confirmed by its read-back,
#   from the Normal it set, to another mode, after a confirmed stop. Establishes:
#   a stopped trigger-mode change, so both watches hold only 0 once the settle
#   interval has passed (applied at the first reply across it, which is dropped,
#   or before a count query known to start after it). Doesn't: an unconfirmed
#   put-back, a put-back to Normal (no change) or one without a confirmed stop:
#   nothing (S2).
# - A confirmed continuous RUN while the stop record stands. The count drops
#   to zero after RUN (SIM_ASSUMPTIONS, Counting). Apply the same delayed zero
#   as for the trigger put-back. An unconfirmed RUN establishes nothing.
# - The automatic SET? save: only as a source above, when it is the STOP's own.
#   An earlier save, or a later NUMAVG read, establishes nothing.
# - A settled count read. Establishes: a completion, if outside a watch (the
#   watch ends); otherwise the watch holds only 0 or that count from then on.
#   Doesn't: an unread, garbled or sentinel reply (S2), nor a read within a
#   settle interval.
# - A restore. Establishes: the count kept (no change to either watch); a
#   zero still to come may be cancelled, so a pending zero is dropped
#   (the stricter guess). The restore watch, from the count read after it if
#   that read began a settle interval after the write, else from the first
#   settled read: channels it turned on (or may have) and, if it found the
#   scope running or couldn't read its run state, every channel. If every
#   digital line read off before it and it turned one on (or may have), all the
#   lines. A Single it stopped is a stop record as above.
# - A digital line turned on by a tool while all of them read off (change_line).
#   Establishes: the restore watch, for every line, from the count read just
#   before the write if it has settled, else from the first settled read. That
#   count is first the standing watch's, so it can still end a restore's. A new
#   record with the same count is refused. Toggling a line kept the record and the
#   count (bench 2026-12-21). What the scope sends for a record taken with no line
#   on hasn't been seen, and the simulator guesses an older collection, or zeros.
#   All lines off and then one back on refuses a record that did hold them (the
#   stricter guess). Doesn't: a line turned on at the panel or by a direct
#   command, which nothing here sees, nor one turned on with another line's state
#   unread. Every on-screen read of lines says their data may be older.
# - A reconnect. The same maker, model and serial can still have the stopped
#   record. A different scope, a recovery probe or a power-on report ends it.
#   Exception: recovery from an unread watch count keeps the record on the
#   same scope. The failed read establishes nothing about completion.
#   The first error read can report a power-on from before a new stop on this
#   connection. It only retires a stop carried over from before the reconnect.
#   The restore watch stands.
# - A verified fresh capture or fetch (completed_acquisition): ends both.
# Where the evidence can't tell, a watch stands: the stopped warning stays, and
# a partial Average the stop doesn't cover is refused.


class _Since:
    """The counts NUMACq can read if no acquisition has completed since an event
    (``consistent``; None while any can). The table above has the sources."""

    def __init__(self, *sources: Iterable[int]) -> None:
        # Several sources describe the same Single: one wrong or stale source
        # can only keep the watch longer.
        self.consistent = frozenset().union(*sources) if sources else None

    def completed(self, count: int) -> bool:
        """Whether a settled count shows a completion since the event. If it
        doesn't, only 0 (a stopped change) or the same count can follow."""
        if self.consistent is not None and count not in self.consistent:
            return True
        self.consistent = frozenset((0, count))
        return False

    def zeroed(self) -> None:
        """A stopped change zeroed the count: any positive count is now one."""
        self.consistent = frozenset((0,))


def _setup_target(reply: str, counts: Iterable[int]) -> int | None:
    """A running Single's acquisitions per record from a SET? reply's :ACQ
    group, read by field name (the bench puts NUME between MOD and NUMAV): 1
    for Sample, NUMAVG for Average; None unless it shows a Single running
    (STOPA SEQ, STATE 1) in a mode and count it can name."""
    units = reply.strip().split(";")
    if len(units) < 2 or units[0] != "*RST" or not units[1].startswith(":ACQ:"):
        return None
    fields: dict[str, str] = {}
    for unit in [units[1].removeprefix(":ACQ:"), *units[2:]]:
        if unit.startswith(":"):
            break
        name, _, value = unit.partition(" ")
        if not value or name in fields:
            return None
        fields[name] = value
    if fields.get("STOPA") != "SEQ" or fields.get("STATE") != "1":
        return None
    if fields.get("MOD") == "SAM":
        return 1
    numav = fields.get("NUMAV", "")
    if fields.get("MOD") == "AVE" and re.fullmatch("[0-9]{1,3}", numav):
        return int(numav) if int(numav) in counts else None
    return None


@dataclass
class _StopObservation:
    """Live state immediately before a STOP or a restore that includes one, and
    whether it has been read (``read``); ``target``, the STOP's own SET?
    save's (``_setup_target``)."""

    running: bool | None = None
    stop_after: StopAfter | None = None
    read: bool = False
    wall: float | None = None
    at: float | None = None
    target: int | None = None


@dataclass(frozen=True)
class TimedScreenImage(ScreenImage):
    """A screen image with the state and time read just before its request."""

    running: bool
    trigger_state: TriggerState
    taken_wall: float


@equipment_class
class ScopeDriver(Driver, metaclass=ABCMeta):
    """The scope equipment class. See the module docstring."""

    capabilities: ClassVar[ScopeCapabilities]
    models: ClassVar[tuple[ScopeModelRow, ...]]
    output_bearing = False
    quarantine_exit = "reenumeration"

    def __init__(
        self, unit: UnitConfig, *, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        super().__init__(unit, sleep=sleep)
        self._services: DriverServices | None = None
        # A save before the first change whose folder couldn't be synced, by
        # unit: its lease epoch and the record, which the next write in that
        # lease syncs again rather than keeping another.
        self._uncertain: dict[str, tuple[int, str]] = {}
        self._arm_permit: ArmPermit | None = None
        self._setups: SetupStore | None = None
        # The stop record and the restore's channels, with their watches (the
        # evidence table above _Since).
        self.stopped_single_generation: int | None = None
        self.stopped_single_wall: float | None = None
        self._stop_identity: Identity | None = None
        self._stop_reconnected = False
        self._unread_watch_count = False
        self._errors_generation: int | None = None
        self._lease_mode_until: float | None = None
        self._stop_since: _Since | None = None
        # Counts read before this clock time may not have settled; the reply
        # that crosses it is dropped too, then a pending zero applies.
        self._settle_until: float | None = None
        self._zero_pending = False
        # At most one extra count query in a write sequence, even if the
        # reply is unusable. A settled count already requested suffices.
        self._count_checked = False
        self.readback_reserve_s = 0.0
        self._stopping: _StopObservation | None = None
        # Each refused channel's refusal. A restore keeps the record and even
        # a positive count.
        self._restored_channels: dict[str, str] = {}
        self._restore_since: _Since | None = None
        # Whether this write sequence has turned a digital line on, and so looked
        # at all of them first (change_line).
        self._lines_checked = False
        # The unit's pending arm (Task 22), and the lock held only to swap it, so
        # ending it waits on nothing else.
        self._pending_arm: PendingArm | None = None
        self._arm_lock = threading.Lock()
        # How an arm ended away from its owner's calls (Task 23's watch), for
        # the next call on the unit to report, once.
        self._arm_notice: str | None = None

    @classmethod
    def check_class(cls) -> None:
        """The class's rules for a family (``Driver.check_class``): no outputs;
        capabilities given; never a clear, nor a status-byte poll; a done check a
        stop at the panel can't pass for; no counter reset without a counter; a hook
        behind each flag that says so; scope rows; every required hook, each a plain
        sync method with its signature; and the class's own methods left alone."""
        name = cls.__qualname__
        if cls.output_bearing is not False:
            raise TypeError(
                f"{name}.output_bearing must be False: a scope has no outputs, and"
                " a scope's calls are refused, when they must be, only on an instrument"
                " without outputs"
            )
        capabilities = getattr(cls, "capabilities", None)
        if not isinstance(capabilities, ScopeCapabilities):
            raise TypeError(
                f"{name}.capabilities must be a ScopeCapabilities, not {capabilities!r}"
            )
        if capabilities.clear_safe_when_busy:
            raise TypeError(
                f"{name}.capabilities.clear_safe_when_busy must be False: the class"
                " never clears a scope (a clear sent while one was busy hung its"
                " USB link until a power cycle)"
            )
        if cls.stb_mode is not StbMode.NONE:
            raise TypeError(
                f"{name}.stb_mode must be StbMode.NONE: polling the status byte"
                " (READ_STB) is a class control request, which the class never"
                " sends a scope"
            )
        if not capabilities.acq_counter and capabilities.done_check != "trigger_status":
            raise TypeError(
                f"{name} has no acquisition counter, so its done_check must be"
                ' "trigger_status": the acquisition state alone can\'t show a'
                " Single finished rather than stopped"
            )
        if capabilities.counter_resets_on_single and not capabilities.acq_counter:
            raise TypeError(
                f"{name}.capabilities.counter_resets_on_single is True, but it has no"
                " acquisition counter to reset"
            )
        for hook, why in _NEEDED.items():
            flag, present = _OPTIONAL[hook]
            if present(capabilities) and _is_default(cls, hook):
                raise TypeError(
                    f"{name}'s capabilities say it has {hook} ({flag}),"
                    f" so it must implement it: the class's own only raises"
                    f" Unsupported{why}"
                )
        rows = [row for row in cls.models if not isinstance(row, ScopeModelRow)]
        if rows:
            raise TypeError(
                f"{name}.models must hold ScopeModelRow rows, not {rows[0]!r}"
            )
        if inspect.isabstract(cls):
            missing = ", ".join(sorted(cls.__abstractmethods__))
            raise TypeError(f"{name} must implement the scope hooks {missing}")
        for method in _CLASS_LAYER:
            if inspect.getattr_static(cls, method) is not vars(ScopeDriver)[method]:
                raise TypeError(
                    f"{name} overrides {method}, the scope class's own policy, which"
                    " a family doesn't change"
                )
        for hook, (positional, keywords) in _SCOPE_HOOKS.items():
            _check_hook(cls, name, hook, positional, keywords)

    # The class's own methods

    def attach(self, services: DriverServices) -> None:
        """Keep the App's services (``Driver.attach``), once, and make the unit's
        setup store (``setups``) from them, with no I/O."""
        if not isinstance(services, DriverServices):
            raise TypeError(f"attach takes DriverServices, not {services!r}")
        if self._services is not None:
            raise RuntimeError(
                f"{self.unit.name}'s driver has its services already: they are"
                " attached once"
            )
        self._services = services
        # Made here, once, before any sequence or tool can ask for it; it writes
        # nothing until a setup is saved.
        root = services.state_dir / "scope" / self.unit.name / "setups"
        self._setups = SetupStore(root, clock=services.wall)

    @property
    def services(self) -> DriverServices:
        """The App's services; refused until the App has attached them."""
        if self._services is None:
            raise RuntimeError(
                f"{self.unit.name}'s driver has no services: the App hasn't attached"
                " them (it does as it starts)"
            )
        return self._services

    @classmethod
    def supports(cls, hook: str) -> bool:
        """Whether the family has ``hook``: every required hook, and an optional one
        whose capability flag says so. The class asks before calling an optional
        hook. ValueError for a name that is no hook."""
        if hook in _OPTIONAL:
            return _OPTIONAL[hook][1](cls.capabilities)
        if hook in _SCOPE_HOOKS:
            return True
        raise ValueError(f"{hook!r} isn't a scope hook")

    def _poll_read[T](
        self, ctx: SequenceContext, read: Callable[[], T], what: str
    ) -> T:
        """One wait-loop read. A reply that breaks its size contract is unknown
        there too: the transport may have consumed it whole and stayed in step,
        but nothing in it is a state, so it quarantines like any other unknown
        reply (as the Tek error-queue reader does)."""
        try:
            return read()
        except ContractViolation as error:
            ctx.poison(
                f"{self.unit.name}'s {what} reply broke its size contract while"
                f" waiting ({error})"
            )

    def poll_running(self, ctx: SequenceContext) -> bool:
        """``running`` for a wait loop: a reply in none of the known forms is
        ambiguous I/O there (``ctx.poison``), so nothing more is sent before
        recovery."""
        value = self._poll_read(ctx, lambda: self.running(ctx), "run state")
        if value is not True and value is not False:
            ctx.poison(
                f"{self.unit.name}'s run state read as none of its known forms while"
                " waiting"
            )
        return value

    def poll_trigger_state(self, ctx: SequenceContext) -> TriggerState:
        """``trigger_state`` for a wait loop: ``"unknown"`` (a reply in none of the
        known forms) is ambiguous I/O there, as in ``poll_running``."""
        state = self._poll_read(ctx, lambda: self.trigger_state(ctx), "trigger state")
        if state not in TRIGGER_STATES or state == "unknown":
            ctx.poison(
                f"{self.unit.name}'s trigger state read as none of its known forms"
                " while waiting"
            )
        return state

    def poll_acquisition_counter(self, ctx: SequenceContext) -> int:
        """``acquisition_counter`` for a wait loop: a reply in none of the known
        forms is ambiguous I/O there, as in ``poll_running``. Unsupported, with
        the hook never called, for a family without a counter."""
        if not self.supports("acquisition_counter"):
            raise Unsupported(self._absent("acquisition_counter"))
        value = self._poll_read(
            ctx, lambda: self.acquisition_counter(ctx), "acquisition count"
        )
        if not (_whole(value) and value >= 0):
            ctx.poison(
                f"{self.unit.name}'s acquisition count read as none of its known"
                " forms while waiting"
            )
        return value

    # Sequences and setups

    @property
    def arm_permit(self) -> ArmPermit | None:
        """The running sequence's arm permit (``sequence_call``), for
        ``begin_write``; None outside one, and in a sequence with none."""
        return self._arm_permit

    @property
    def setups(self) -> SetupStore:
        """The unit's setup store, ``<state_dir>/scope/<unit>/setups/``, dated by
        the App's wall clock: made as the services are attached, and refused
        until then, as ``services`` is. It writes nothing until a setup is
        saved."""
        if self._setups is None:
            self.services  # noqa: B018 - refuses, saying why
        assert self._setups is not None
        return self._setups

    async def sequence_call[T](
        self,
        call: CallContext,
        fn: Callable[[SequenceContext], T],
        *,
        label: str,
        deadline_s: float,
        writes: bool,
        arm_permit: ArmPermit | None = None,
        before_framing: Callable[[SequenceContext], None] | None = None,
    ) -> T:
        """Run ``fn`` as one sequence on the unit's worker, as every scope tool
        does: ``in_sequence`` on the worker's thread, labelled ``<unit>_<label>``,
        with the call's authority. ``writes`` claims the unit's lease as the
        worker admits it and frames the body as a write sequence. An optional
        ``before_framing`` checks the identified model without I/O."""
        _check_permit(arm_permit)
        worker = call.app.workers[self.unit.name]

        def sequence(ctx: SequenceContext) -> T:
            notice = self._take_arm_notice()
            if notice is not None:
                ctx.note(notice)
            if before_framing is not None:
                # A local validation failure sends nothing, including error reads.
                ctx.skip_error_collection()
                before_framing(ctx)
            return self.in_sequence(ctx, fn, writes=writes, arm_permit=arm_permit)

        return await worker.submit(
            sequence,
            label=f"{self.unit.name}_{label}",
            authority=call.authority,
            writes=writes,
            deadline_s=deadline_s,
        )

    def in_sequence[T](
        self,
        ctx: SequenceContext,
        fn: Callable[[SequenceContext], T],
        *,
        writes: bool,
        arm_permit: ArmPermit | None = None,
    ) -> T:
        """The sequence ``sequence_call`` runs, on the worker's thread: ``HEADer
        OFF`` first, in ``ctx.framing()`` (no write, no lease; a family whose
        replies carry no headers sends nothing), then ``fn``; when ``writes``,
        both inside ``write_sequence``, whose ``begin_write`` comes before them and
        sends nothing (it refuses a scope taken back before any I/O).
        ``arm_permit`` stands on the driver until the sequence ends, however it
        ends (one sequence runs on a unit at a time)."""
        _check_permit(arm_permit)
        if type(writes) is not bool:
            raise TypeError(f"writes must be True or False, not {writes!r}")
        self._arm_permit = arm_permit
        try:
            if writes:
                # begin_write first: on a scope taken back it refuses before any
                # I/O, HEADer OFF included.
                with self.write_sequence(ctx):
                    self._header_off(ctx)
                    return fn(ctx)
            self._header_off(ctx)
            return fn(ctx)
        finally:
            self._arm_permit = None

    def _header_off(self, ctx: SequenceContext) -> None:
        if self.capabilities.header_mode == "off_command":
            with ctx.framing():
                ctx.send("header", {"state": "OFF"})

    def begin_write(
        self, ctx: SequenceContext, *, turning_off: bool = False
    ) -> list[str]:
        """A write sequence's start (``write_sequence``): on a unit taken back (the
        user's, or treated as such since the lease file was set aside at start-up)
        a write is refused before any I/O, until the user approves
        ``bench_reclaim``. A scope has no remote mode to enter and nothing to turn
        off, so it finds nothing otherwise.

        While an arm is pending (Task 22), a write sequence without an arm permit
        (``arm_permit``) is refused before any I/O too: every scope tool's but the
        fetch's, the screenshot's, the exact cancel's and the lease-end
        clean-up's, and ``command_set``'s, which never has one. A turn-off is
        never refused. An arm from an earlier connection (reconnected, or
        quarantined and recovered) never blocks: the first write but a fetch or
        a cancel, which clean it up as the owner asked, ends it unsent and goes
        ahead, its result saying so. An arm whose lease ended still refuses."""
        if not turning_off and ctx.remote_hold() == "taken_back":
            raise self._taken_back(ctx)
        arm = self._pending_arm
        if (
            not turning_off
            and arm is not None
            and arm.generation != ctx.unit.generation
            and self._arm_permit not in ("fetch", "cancel")
        ):
            if self.end_arm("reconnected", expected=arm) is arm:
                ctx.note(f"{RECONNECTED}. {MAY_BE_ARMED}.")
            arm = None
        if not turning_off and arm is not None and self._arm_permit is None:
            raise self._armed(ctx, arm)
        self._count_checked = False
        self._lines_checked = False
        self.readback_reserve_s = 0.0
        return []

    def _armed(self, ctx: SequenceContext, arm: PendingArm) -> ToolError:
        """A write's refusal while an arm is pending, sent nothing (the error queue
        left unread)."""
        ctx.skip_error_collection()
        unit = self.unit.name
        return ToolError(
            f"{unit} has a pending arm (session {arm.session_public_id}'s), so"
            f" {unchanged(ctx)}",
            unit=unit,
            next_step=(
                f"take its record with {unit}_fetch, or cancel it with"
                f' {unit}_configure and {{"run": false}} alone; {unit}_status and'
                " reads still work"
            ),
        )

    @property
    def pending_arm(self) -> PendingArm | None:
        """The unit's pending arm, or None (Task 22)."""
        return self._pending_arm

    def end_arm(
        self, reason: str, *, expected: PendingArm | None = None
    ) -> PendingArm | None:
        """End the unit's pending arm, if any, and return it: a fetch's result or
        refusal, a cancel, a lost arm's next write, and Task 23's watch poll,
        ``on_drop`` and lease-end clean-up. With ``expected``, only that arm
        ends (None returned otherwise). It only swaps the record under a lock
        held for that alone: no I/O, no logging, no wait on the worker or the
        event loop, so the worker's thread can call it from ``on_drop``.
        ``reason`` is the caller's, for its own report."""
        del reason
        with self._arm_lock:
            arm = self._pending_arm
            if expected is not None and arm is not expected:
                return None
            self._pending_arm = None
        return arm

    def _set_arm(self, arm: PendingArm) -> None:
        with self._arm_lock:
            self._pending_arm = arm

    def leave_arm_notice(self, text: str) -> None:
        """Leave ``text`` for the next call on the unit to report (Task 23's
        watch, its ``on_drop`` and the lease-end clean-up): it replaces any
        notice not yet reported. No I/O; any thread."""
        with self._arm_lock:
            self._arm_notice = text

    def _take_arm_notice(self) -> str | None:
        with self._arm_lock:
            notice, self._arm_notice = self._arm_notice, None
        return notice

    def _arm_lost(self, ctx: SequenceContext, arm: PendingArm) -> str | None:
        """Why the pending arm can no longer be fetched, or None: a new
        connection generation since the arm, or the arm's lease ended."""
        if arm.generation != ctx.unit.generation or ctx.unit.health is not Health.OK:
            return RECONNECTED
        unit = self.unit.name
        if (
            not self.services.holds_lease(unit, arm.session_key)
            or self.services.lease_epoch(unit) != arm.lease_epoch
        ):
            return LEASE_ENDED
        return None

    def _put_back(self, ctx: SequenceContext, mode: str, *, stop: bool) -> bool | None:
        """A cancel's clean-up: stop first if ``stop``, then put the arm's trigger
        mode back, both as a clean-up's put-backs, so they go on a call cancelled
        meanwhile. The run state read after the stop (None without one, or
        unread): only False says the scope stopped."""
        running: bool | None = None
        with ctx.cleanup():
            if stop:
                _, running = self.stop_and_check(ctx)
            accepted = self.trigger_set(ctx, TriggerChange(mode=mode))
        if accepted.mode != mode:
            raise ToolError(
                "couldn't confirm the original trigger mode was restored",
                unit=self.unit.name,
            )
        # Without ``stop``, the cancel put it back only once confirmed stopped.
        if not stop or running is False:
            self.trigger_put_back(ctx, mode)
        return running

    def trigger_put_back(self, ctx: SequenceContext, mode: str) -> None:
        """An arm's trigger mode put back from Normal and confirmed, with the
        scope confirmed stopped: a stopped trigger-mode change, unless the mode
        was Normal (the evidence table above _Since)."""
        if mode == "normal":
            return
        self.count_reset_pending(ctx)

    def count_reset_pending(self, ctx: SequenceContext) -> None:
        """A confirmed change zeroes the count after a lag (see _Since)."""
        settled = ctx.clock() + COUNT_SETTLE_S
        self._settle_until = max(self._settle_until or settled, settled)
        self._zero_pending = True

    def _cancel(
        self, ctx: SequenceContext, args: ConfigureIn, arm: PendingArm
    ) -> ConfigureOut:
        """The exact cancel of a pending arm. It ends the arm, and puts the arm's
        trigger mode back, only once a run state read says stopped. An ignored or
        unread stop is sent and checked once more. Still not confirmed, the arm
        stays pending, its mode not put back: the scope may still be armed in
        Normal, and the guard keeps other writes off it until a fetch (which
        stops it and puts the mode back) or another cancel. After ambiguous I/O
        nothing more is sent, and the arm is left to end as lost."""
        unit = self.unit.name
        mode = arm.trigger_mode_to_restore
        result: ConfigureOut | None = None
        running: bool | None = None
        try:
            result = apply_changes(self, ctx, args)
            accepted = None if result.run is None else result.run.accepted
            running = accepted if isinstance(accepted, bool) else None
        finally:
            if (
                running is not False
                and ctx.transport is not None
                and not ctx.transport.poisoned
            ):
                with ctx.cleanup():
                    _, running = self.stop_and_check(ctx)
                if result is not None:
                    result.run = Setting(
                        requested=False,
                        accepted="not read" if running is None else running,
                    )
            if running is False:
                self.end_arm("cancelled")
                self._put_back(ctx, mode, stop=False)
            elif result is None:
                ctx.note(
                    f"The arm is still pending: {unit} wasn't confirmed stopped, so"
                    f" its trigger mode ({mode}) wasn't put back."
                )
        if running is not False:
            read = "unreadable" if running is None else "still running"
            raise ToolError(
                f"couldn't confirm {unit} stopped: after a second STOP its run"
                f" state read {read}. The arm is still pending and its trigger"
                f" mode ({mode}) wasn't put back; the scope may still be armed"
                " in Normal",
                unit=unit,
                next_step=(
                    f'cancel again with {unit}_configure and {{"run": false}}'
                    f" alone, or take the record with {unit}_fetch"
                ),
            )
        assert result is not None
        result.notes.append(
            "The pending arm was cancelled: the scope was stopped and its"
            f" trigger mode put back ({mode})."
        )
        return result

    def _start_watch(self, call: CallContext, arm: PendingArm) -> None:
        """Where the arm's watch starts (Task 23): as ``<unit>_arm``'s sequence
        sets the arm. Its first poll, the worker's own item, comes only after
        that sequence's item has ended, its claim given up and its automatic
        lease set. Scheduling sends nothing."""
        del call
        start_watch(self, self.unit.name, arm)

    def _taken_back(self, ctx: SequenceContext) -> ToolError:
        """A write's refusal on a unit taken back: nothing further is changed
        (``unchanged`` says whether the call's earlier settings went; a read's
        framed HEADer OFF may have gone before it), and the
        worker leaves the error queue unread. It gives the takeover's own reason
        where it isn't the user's (``ctx.takeover_why``)."""
        ctx.skip_error_collection()
        unit = self.unit.name
        why = ctx.takeover_why
        if why is None:
            what = f"{TAKEN_BACK}: {unit} is the user's, so {unchanged(ctx)}"
        else:
            what = f"{TREATED_AS_TAKEN_BACK} ({why}), so {unchanged(ctx)}"
        return ToolError(
            what,
            unit=unit,
            next_step=(
                f"writes to {unit} are refused until the user approves"
                " bench_reclaim; its reads still work"
            ),
        )

    def before_write(self, ctx: SequenceContext, form: Form) -> None:
        """Just before each write of the caller's goes out: none once the call is
        known cancelled (checked first, whatever else holds) but a clean-up's
        put-backs (``ctx.cleaning``), none on a unit taken back, a clean-up's
        included, and the save before the first change (Design 8; the module
        docstring has the rule): when the
        unit's lease epoch (``services.lease_epoch``) isn't the one its setup was
        last kept for (``services.setup_kept``, 0 before any), read the setup
        (``setup_text``) and keep it as "before the first change", mark the epoch
        (``services.mark_setup_kept``, saved with the leases, so a lease that
        lasts a restart is kept for once), then check the call's cancellation
        again before the write. Decided as each write goes, so a lease a
        ``bench_reserve`` began before any write gets its save too.

        It saves nothing in the lease-end clean-up (``arm_permit`` "cleanup",
        Task 22), which only stops the scope and puts its trigger mode back once
        the lease has ended, and records nothing then, so the next lease's first
        change still saves; nor for a family without setups (``supports_setups``
        False); nor for a write with no session (``ctx.authority.session`` None),
        which neither saves nor marks the lease, so the session's first write in
        it still saves. A save that fails refuses the write: ToolError, nothing changed. A
        save stored whose folder couldn't be synced refuses it too, naming the
        record; the next write in the lease syncs that record again instead of
        keeping another."""
        saved = self._prepare_write(ctx)
        if self._stopping is not None:
            if saved or not self._stopping.read:
                # SET? and keeping the setup can take seconds. Read the live
                # state after them. A restore reads it before its busy marker
                # (_send_stop), and again here only if a save came in between.
                self._observe_stop(ctx, self._stopping)
            else:
                # No live reads now, but the lease lookups above can wait on
                # the leases' lock: a takeover or cancel known meanwhile still
                # stops the write.
                self._check_held(ctx)
            # Date the send, after any setup save and before a restore's
            # long silence. Only a confirmed stop keeps this observation.
            self._stopping.wall = self.services.wall()
            self._stopping.at = ctx.clock()
        elif (
            not ctx.cleaning
            and not self._count_checked
            and self.stopped_single(ctx.unit.generation)
            and self.supports("acquisition_counter")
            and (form.internal is None or form.wire == "ACQuire:STOPAfter")
        ):
            # The first setting (direct or typed), or the mode write before
            # RUN, can be our last chance to see a completion. A restore
            # already reads the count in its status before the write.
            self._settle_counts(ctx)
            if (
                self._settle_until is None
                and ctx.remaining_s() - self.readback_reserve_s
                >= ctx._form("acquire.numacq", "query").deadline_s
            ):
                self._count_checked = True
                try:
                    # observe_reply applies the usual evidence rules. Never
                    # poll, wait for settling or require a usable answer.
                    self.acquisition_counter(ctx)
                except ContractViolation, Refused:
                    # A fully consumed bad reply or an unsent query is safe
                    # to continue past. Ambiguous I/O still needs recovery.
                    pass
                self._check_held(ctx)
        # A direct command, a tool or a clean-up can change what bench_status
        # shows. Drop the old readings before the send, even if it later times out.
        ctx.unit.snapshot = None
        ctx.unit.snapshot_at = None

    def _observe_stop(
        self, ctx: SequenceContext, observation: _StopObservation
    ) -> None:
        """Read the live state into ``observation`` just before a STOP, or a
        restore that includes one, and refuse it on a unit taken back or a call
        cancelled meanwhile but a clean-up's. A garbled reply reads None; a
        timeout or ambiguous I/O raises before anything is sent."""
        observation.stop_after = self.stop_after(ctx)
        observation.running = self.running(ctx)
        observation.read = True
        self._check_held(ctx)

    def _check_held(self, ctx: SequenceContext) -> None:
        """Recheck takeover and cancellation after a pre-write read.
        A clean-up's put-backs still go on a cancelled call."""
        if self.services.taken_back(self.unit.name):
            raise self._taken_back(ctx)
        if not ctx.cleaning:
            ctx.check_cancelled()

    def _prepare_write(self, ctx: SequenceContext, text: str | None = None) -> bool:
        """Keep the pre-change setup once per lease; whether it kept one now."""
        unit = self.unit.name
        # No write the caller asked for once the call is known cancelled, ahead
        # of every shortcut: in a lease already kept for, between two settings,
        # or in a read's writes. A clean-up's put-backs still go (a capture puts
        # its trigger mode back). A scope has no outputs, so this is never a
        # turn-off's path.
        if not ctx.cleaning:
            ctx.check_cancelled()
        # No write, and so no save, on a unit taken back: asked as each write
        # goes, so a read's writes (waveform_read's DATa settings) are refused too.
        if self.services.taken_back(unit):
            raise self._taken_back(ctx)
        # A write with no session behind it (the service's own: a clean-up, a
        # poll) keeps no setup and marks no lease, whatever the epoch says: a
        # bench_reserve, or a claim refused before it wrote, can leave the epoch
        # new without any session's write.
        session = ctx.authority.session
        if session is not None:
            epoch = self.services.lease_epoch(unit)
            kept = self.services.setup_kept(unit)
        # The lookups can wait on the leases' lock: a cancel known meanwhile
        # stops the write too, in a lease already kept for.
        if not ctx.cleaning:
            ctx.check_cancelled()
        if session is None or kept == epoch:
            return False
        if self._arm_permit == "cleanup" or not self.supports("setup_text"):
            return False
        record = self._confirm_uncertain(ctx, epoch)
        if record is None:
            try:
                if text is None:
                    text = self.setup_text(ctx)
                record = self._save_setup(ctx, "before the first change", text)
            except SetupUncertain as e:
                self._uncertain[unit] = (epoch, e.record.id)
                raise self._uncertain_refusal(ctx, e) from e
            except (StoreRefused, OSError) as e:
                raise ToolError(
                    f"couldn't keep {unit}'s setup before the first change in this"
                    f" lease ({e}); {unchanged(ctx)}",
                    unit=unit,
                    command="SET?",
                    next_step="check the state directory's disk, then call again",
                ) from e
        self.services.mark_setup_kept(unit, epoch, record.id)
        # SET? took seconds: a caller gone meanwhile gets no write.
        if not ctx.cleaning:
            ctx.check_cancelled()
        return True

    def _confirm_uncertain(
        self, ctx: SequenceContext, epoch: int
    ) -> SetupRecord | None:
        """Return the earlier save once its folder sync succeeds
        (``SetupStore.confirm``). One that still
        can't be synced refuses the write again; one that can't be read (gone,
        or damaged) is forgotten, and the setup is read and kept anew."""
        unit = self.unit.name
        pending = self._uncertain.pop(unit, None)
        if pending is None or pending[0] != epoch:
            return None
        try:
            return self.setups.confirm(pending[1])
        except SetupUncertain as e:
            self._uncertain[unit] = pending
            raise self._uncertain_refusal(ctx, e) from e
        except StoreRefused as e:
            log.warning("%s: %s; its setup is read again", unit, e)
            return None

    def _uncertain_refusal(
        self, ctx: SequenceContext, error: SetupUncertain
    ) -> ToolError:
        unit = self.unit.name
        return ToolError(
            f"kept {unit}'s setup before the first change in this lease as"
            f" {error.record.id}, but {error.uncertainty}; {unchanged(ctx)}",
            unit=unit,
            command="SET?",
            next_step=(
                "check the state directory's disk, then call again: the next write"
                f" in this lease syncs {error.record.id} again before it is sent"
            ),
        )

    def _save_setup(
        self, ctx: SequenceContext, reason: SetupReason, text: str | None = None
    ) -> SetupRecord:
        """Read the setup, unless ``text`` holds it already read, and store it with
        ``reason``, the unit's identity and the call's session."""
        identity = ctx.unit.identity
        if identity is None:  # the worker identifies before any hook runs
            raise ToolError(
                f"{self.unit.name} hasn't been identified", unit=self.unit.name
            )
        if text is None:
            text = self.setup_text(ctx)
        if not isinstance(text, str) or not text.strip():
            raise ToolError(
                f"{self.unit.name}'s reply to SET? was empty, so its setup couldn't"
                f" be kept; {unchanged(ctx)}",
                unit=self.unit.name,
                command="SET?",
                next_step="call again; if the reply stays empty, the scope's"
                " status and its error queue may say why",
            )
        session = ctx.authority.session
        return self.setups.save(
            text,
            unit=self.unit.name,
            model=identity.row.idn_model,
            firmware=identity.firmware,
            session_public_id=None if session is None else public_id(session),
            reason=reason,
        )

    def _absent(self, hook: str) -> str:
        flag = _OPTIONAL[hook][0]
        return (
            f"{self.unit.name}: the {self.family_label} family has no {hook}: its"
            f" capabilities say so ({flag} doesn't hold)"
        )

    # Session

    def read_errors(self, ctx: SequenceContext) -> list[str]:
        """The scope's errors since the last read, each as ``"<code> <text>"``,
        clearing them. Optional: flag ``error_model != "none"``."""
        raise Unsupported(self._absent("read_errors"))

    @abstractmethod
    def panel_lock_state(self, ctx: SequenceContext) -> PanelLock:
        """Whether the front panel is locked; ``"unknown"`` where it can't be read
        (``panel_lock == "unknown"``) or the reply is in none of the known forms."""

    def panel_release(self, ctx: SequenceContext) -> None:
        """Release a locked front panel (the class never locks one). Optional: flag
        ``panel_lock == "query_and_release"``."""
        raise Unsupported(self._absent("panel_release"))

    # Channels

    @abstractmethod
    def channel_get(self, ctx: SequenceContext, ch: str) -> ChannelSettings:
        """Channel ``ch``'s settings as read."""

    @abstractmethod
    def channel_set(
        self, ctx: SequenceContext, ch: str, change: ChannelChange
    ) -> ChannelSettings:
        """Write only the fields ``change`` gives, then return the settings read
        back (the scope rounds and clamps)."""

    def scale_for_offset(self, rendered: str) -> Fraction:
        """Tip V/div for offset preflight after any known scale truncation."""
        return Fraction(rendered)

    @abstractmethod
    def probe_ratio_settable(self, ctx: SequenceContext, ch: str) -> bool:
        """Whether ``ch``'s probe ratio may be set: False where the probe sets its
        own."""

    def require_probe_ratio(self, ctx: SequenceContext, ch: str) -> None:
        """Refuse a manual ratio. Families with probe identification name the
        type from the same query that decides the refusal."""
        if not self.probe_ratio_settable(ctx, ch):
            raise ToolError(f"{ch}'s probe ratio can't be set", unit=self.unit.name)

    def digital_get(
        self, ctx: SequenceContext, *, timebase: bool = True
    ) -> DigitalSettings:
        """Read the digital settings of a model with digital inputs."""
        raise Unsupported("This scope has no digital lines")

    def line_on(self, ctx: SequenceContext, line: Line) -> bool | None:
        """Whether ``line`` is on (displayed), from one query. None: not read, which
        is never reported as off."""
        raise Unsupported("This scope has no digital lines")

    def line_set(
        self,
        ctx: SequenceContext,
        line: Line,
        *,
        enabled: bool | None = None,
        label: str | None = None,
        threshold_v: float | None = None,
    ) -> LineSettings:
        """Set a line or its shared threshold, then read the settings back. Tools
        turn a line on through ``change_line``."""
        raise Unsupported("This scope has no digital lines")

    def digital_lines(self, ctx: SequenceContext) -> list[Line]:
        """The identified model's digital lines, in order: none on a DPO."""
        identity = ctx.unit.identity
        assert identity is not None and isinstance(identity.row, ScopeModelRow)
        row = identity.row
        return [n for n in get_args(Line) if row.source_number(n) is not None]

    def change_line(
        self,
        ctx: SequenceContext,
        line: Line,
        *,
        enabled: bool | None = None,
        label: str | None = None,
    ) -> LineSettings:
        """``line_set``, for every tool that turns a line on. The first line a call
        turns on while all of them read off leaves a mark: the record on screen was
        taken with no line on, so none is read from it until a later acquisition
        completes (the evidence table above _Since). With a line's state unread they
        didn't all read off, so there's no mark."""
        since = None
        if enabled and not self._lines_checked:
            self._lines_checked = True
            lines = self.digital_lines(ctx)
            if all(self.line_on(ctx, other) is False for other in lines):
                count = self._settled_count(ctx)
                since = _Since() if count is None else _Since((0, count))
        try:
            return self.line_set(ctx, line, enabled=enabled, label=label)
        finally:
            # Marked even if the read-back failed, but not if nothing was sent.
            if since is not None and ctx.wrote:
                why = (
                    f"every digital line was off until Beamfind turned on {line}, and"
                    " no later acquisition has been observed, so the record on screen"
                    " may hold no digital data of its own. Its channels can still be"
                    " read, and a new capture overwrites it"
                )
                self._restored_channels.update(dict.fromkeys(lines, why))
                self._restore_since = since

    def _settled_count(self, ctx: SequenceContext) -> int | None:
        """The acquisition count, which its reply also offers to the standing watches
        (``observe_reply``). None if it can't be read or hasn't settled."""
        self._settle_counts(ctx)
        if self._settle_until is not None or not self.supports("acquisition_counter"):
            return None
        try:
            return self.acquisition_counter(ctx)
        except ContractViolation, Refused:
            # As before a write: a bad reply read whole, or a query not sent.
            return None

    def level_channel(self, ctx: SequenceContext) -> str:
        """The channel whose level a change without a source would set."""
        source = self.trigger_get(ctx).source
        identity = ctx.unit.identity
        if (
            source is None
            or identity is None
            or identity.row.source_number(source) is None
        ):
            raise ToolError(
                f"a trigger level needs a channel source. The source is {source or 'not read'}",
                unit=self.unit.name,
            )
        return source

    # Timebase

    @abstractmethod
    def timebase_get(self, ctx: SequenceContext) -> Timebase:
        """The timebase as read."""

    @abstractmethod
    def timebase_set(self, ctx: SequenceContext, change: TimebaseChange) -> Timebase:
        """Write only the fields ``change`` gives, then return the timebase read
        back."""

    # Trigger

    @abstractmethod
    def trigger_get(self, ctx: SequenceContext) -> TriggerSettings:
        """The trigger as read."""

    @abstractmethod
    def trigger_set(
        self, ctx: SequenceContext, change: TriggerChange | LogicChange
    ) -> TriggerSettings:
        """Write only the fields ``change`` gives, then return the trigger read
        back."""

    @abstractmethod
    def trigger_state(self, ctx: SequenceContext) -> TriggerState:
        """The trigger state as read. On a reply in none of the known forms, return
        ``"unknown"`` at once, sending nothing more: in a wait loop the class reads
        it with ``poll_trigger_state``, which treats that as ambiguous I/O."""

    @abstractmethod
    def force_trigger(self, ctx: SequenceContext) -> None:
        """Force a trigger (where ``force_needs_ready``, the class waits for the
        trigger to be ready first)."""

    # Acquisition

    @abstractmethod
    def acquisition_get(self, ctx: SequenceContext) -> AcquisitionSettings:
        """The acquisition as read."""

    @abstractmethod
    def acquisition_set(
        self, ctx: SequenceContext, change: AcquisitionChange
    ) -> AcquisitionSettings:
        """Write only the fields ``change`` gives, then return the acquisition read
        back."""

    def acquisition_write(
        self, ctx: SequenceContext, change: AcquisitionChange
    ) -> None:
        """Send the settings. Families that can defer read-back until after
        STOP implement the write separately."""
        self.acquisition_set(ctx, change)

    @abstractmethod
    def run(self, ctx: SequenceContext) -> None:
        """Start acquiring continuously."""

    @abstractmethod
    def stop(self, ctx: SequenceContext) -> None:
        """Stop acquiring."""

    @abstractmethod
    def arm_single(self, ctx: SequenceContext) -> None:
        """Arm one acquisition, which stops the scope once done
        (``single_style``)."""

    @abstractmethod
    def running(self, ctx: SequenceContext) -> bool | None:
        """Whether the scope is acquiring. On a reply in none of the known forms,
        return None (not read) at once, sending nothing more: in a wait loop the
        class reads it with ``poll_running``, which treats that as ambiguous
        I/O."""

    @abstractmethod
    def stop_after(self, ctx: SequenceContext) -> StopAfter | None:
        """Whether the scope stops after one acquisition (``"sequence"``) or runs
        until stopped (``"runstop"``), so a Run pressed at the panel shows; None:
        not read."""

    def acquisition_counter(self, ctx: SequenceContext) -> int | None:
        """The acquisition count. On a reply in none of the known forms, return None
        (not read) at once, sending nothing more: in a wait loop the class reads it
        with ``poll_acquisition_counter``, which treats that as ambiguous I/O.
        Optional: flag ``acq_counter``."""
        raise Unsupported(self._absent("acquisition_counter"))

    def record_triggered(self, ctx: SequenceContext) -> bool | None:
        """Once a single has ended, whether the record the scope holds came from a
        trigger (or a force), so a stop at the panel isn't taken for a finished
        Single; None: not read. Optional: a family without an acquisition counter
        has it (flag ``not acq_counter``), such as the Rigol DS1000Z, whose
        ``:TRIGger:POSition?`` reads -2 with no trigger (its programming guide,
        p. 2-166)."""
        raise Unsupported(self._absent("record_triggered"))

    # Waveform

    @abstractmethod
    def channel_on(self, ctx: SequenceContext, ch: str) -> bool:
        """Whether ``ch`` is on (displayed): the precondition for every query about
        its record. A reply it can't read raises a ToolError, never False: unknown
        is never reported as off."""

    @abstractmethod
    def waveform_read(
        self, ctx: SequenceContext, ch: str, *, width: Literal[1, 2]
    ) -> RawWaveform:
        """Transfer ``ch``'s whole record, ``width`` bytes a sample, checking the
        family's preconditions first: the one transfer path."""

    @abstractmethod
    def to_waveform(self, raw: RawWaveform) -> Waveform:
        """Turn a transferred record into the calibrated waveform. No I/O."""

    def digital_read(self, ctx: SequenceContext, lines: Sequence[Line]) -> RawDigital:
        """Transfer the whole digital record, checking the family's preconditions
        first: each of ``lines`` must read as on just before every query about the
        record. The samples of all the lines come together."""
        raise Unsupported("This scope has no digital lines")

    def to_digital(self, raw: RawDigital) -> DigitalSamples:
        """Turn a transferred digital record into the words to store. No I/O."""
        raise Unsupported("This scope has no digital lines")

    # Setups

    def setup_text(self, ctx: SequenceContext) -> str:
        """The scope's setup as text, to store. Optional: flag
        ``supports_setups``."""
        raise Unsupported(self._absent("setup_text"))

    def learn_check(self, text: str) -> LearnCheck:
        """Check a stored setup before it is sent back. No I/O. Optional: flag
        ``supports_setups``."""
        raise Unsupported(self._absent("learn_check"))

    def setup_send(self, ctx: SequenceContext, body: str) -> None:
        """Send a setup ``learn_check`` passed. Optional: flag
        ``supports_setups``."""
        raise Unsupported(self._absent("setup_send"))

    # Screen

    def screen_image(self, ctx: SequenceContext) -> TimedScreenImage:
        """The screen as a PNG, putting back what it changed. Optional: flag
        ``supports_screenshots``."""
        raise Unsupported(self._absent("screen_image"))

    # Outputs

    @abstractmethod
    def outputs_inventory(self) -> list[str]:
        """The scope's own outputs, each described, such as a probe compensation
        terminal that is always on. No I/O."""

    # Status

    def _channels(self, ctx: SequenceContext) -> dict[str, ChannelSettings]:
        identity = ctx.unit.identity
        if identity is None:
            raise ToolError(
                f"{self.unit.name} hasn't been identified", unit=self.unit.name
            )
        row = identity.row
        assert isinstance(row, ScopeModelRow)
        return {
            f"CH{n}": self.channel_get(ctx, f"CH{n}")
            for n in range(1, row.analog_channels + 1)
        }

    def _compact(
        self,
        channels: dict[str, ChannelSettings],
        running: bool | None,
        trigger_state: TriggerState,
    ) -> dict:
        # A list of just the channels seen on would lose the difference
        # between a channel read as off and one we couldn't read.
        return {
            "observed_at": self.services.wall(),
            "running": running,
            "trigger_state": trigger_state,
            "enabled_channels": {ch: s.enabled for ch, s in channels.items()},
        }

    def snapshot(self, ctx: SequenceContext) -> dict:
        """The worker's start-up reading for bench_status, after connection setup."""
        return self._compact(
            self._channels(ctx), self.running(ctx), self.trigger_state(ctx)
        )

    def _status(self, ctx: SequenceContext, *, restoring: bool = False) -> ScopeStatus:
        channels = self._channels(ctx)
        identity = ctx.unit.identity
        assert identity is not None
        digital = (
            self.digital_get(ctx, timebase=not restoring)
            if identity.row.digital_channels
            else None
        )
        timebase = self.timebase_get(ctx)
        trigger = self.trigger_get(ctx)
        acquisition = self.acquisition_get(ctx)
        self.observe_lease_acquisition(ctx, acquisition)
        state = self.trigger_state(ctx)
        # A Single can finish between queries. Both views use the same readings.
        snap = self._compact(channels, acquisition.running, state)
        ctx.unit.snapshot = snap
        ctx.unit.snapshot_at = snap["observed_at"]
        # Shown, never ended here: only a fetch or a cancel puts its trigger
        # mode back.
        arm = self._pending_arm
        lost = None if arm is None else self._arm_lost(ctx, arm)
        if lost is not None:
            lost = f"{lost}. {MAY_BE_ARMED}"
        view = None if arm is None else ArmView.of(arm, lost)
        notices = list(ctx.unit.notices)
        frozen = ctx.frozen_notice
        if frozen is not None:
            notices.append(frozen)
        result = ScopeStatus(
            pending_arm=view,
            model=identity.row.idn_model,
            firmware=identity.firmware,
            health=ctx.unit.health,
            running=acquisition.running,
            trigger_state=state,
            channels=channels,
            digital=digital,
            timebase=timebase,
            trigger=trigger,
            acquisition=acquisition,
            last_capture_id=None,
            saved_setup_id=None,
            outputs=self.outputs_inventory(),
            notices=notices,
        )
        result._generation = ctx.unit.generation
        return result

    @tool(name="status", title="Scope status", effect=Effect.PASSIVE)
    async def status(self, call: CallContext, args: StatusArgs) -> ScopeStatus:
        """Check the scope's settings and status without changing them.
        Read the channels, digital lines where fitted, timebase, trigger and
        acquisition without interrupting a pending arm. The trigger fields
        source, slope and level_v are omitted unless the trigger type reads
        as edge. Pattern shows when, state shows
        the clock, and logic means the active conditions can't be described.
        A null reading is unavailable or inapplicable. An unread trigger state
        is "unknown". See notices for what the trigger reply can establish.
        Includes fixed outputs, the last capture ID and the live lease's
        automatic pre-change setup ID."""
        result = await self.sequence_call(
            call,
            self._status,
            label="status",
            deadline_s=STATUS_SEQUENCE_S,
            writes=False,
        )
        unit = self.unit.name
        # Keep disk reads off the worker so a slow disk can't delay an arm watch.
        store = call.app.capture_store
        if store is None:
            result.notices.append("The capture store is unavailable")
        else:
            try:
                captures = await anyio.to_thread.run_sync(
                    lambda: store.list(limit=1, unit=unit),
                    limiter=call.app.capture_read_limiter,
                )
                if captures:
                    result.last_capture_id = captures[0].id
            except (StoreRefused, OSError) as e:
                result.notices.append(f"Couldn't list {unit}'s captures ({e})")
        result.saved_setup_id = await anyio.to_thread.run_sync(
            self._lease_setup, call, result.notices, limiter=call.app.disk_read_limiter
        )
        # Error collection can close and reopen the link after _status, and
        # another call can reconnect while we read the stores. Check generation
        # last, with no more waits before delivery. Preserve the worker's notes.
        state = call.app.workers[unit].state
        if (
            not state.connected
            or state.health != result.health
            or state.generation != result._generation
        ):
            error = ToolError(
                f"{unit}'s connection or health changed during status."
                " This call returns no readings.",
                unit=unit,
                next_step=f"retry {unit}_status when the scope is back in service",
            )
            for note in result.notes:
                error.add_note(note)
            raise error
        return result

    def _lease_setup(self, call: CallContext, notices: list[str]) -> str | None:
        """Check the file outside the lease lock. A lease can end during the read."""
        unit = self.unit.name
        leases = call.app.leases
        setup_id = leases.live_setup_id(unit)
        if setup_id is None:
            return None
        try:
            record, _ = self.setups.get(setup_id)
        except (StoreRefused, OSError) as e:
            notices.append(f"Couldn't read {unit}'s saved setup ({e})")
            return None
        if record.unit != unit or record.reason != "before the first change":
            notices.append(f"Setup {setup_id} isn't an automatic save for {unit}")
            return None
        return setup_id if leases.live_setup_id(unit) == setup_id else None

    @tool(name="configure", title="Configure the scope", effect=Effect.CONFIGURE)
    async def configure(self, call: CallContext, args: ConfigureIn) -> ConfigureOut:
        """Change the scope's settings, start recording or stop recording.
        Set channels, digital lines, timebase, trigger and acquisition, then
        optionally run continuously (true) or stop (false). An edge source,
        slope or level selects edge. Mode and holdoff alone keep the type.
        With a digital source, level_v sets the threshold for all eight lines in
        its group, D0-D7 or D8-D15.
        For pattern or state, give type and a pattern of high or low D lines.
        Lines left out are ignored. Pattern takes when: "true" (the default),
        {"longer_than_s": 1e-6} or {"shorter_than_s": 1e-6}, from 2 ns to 4 s.
        State takes a clock with a separate line and rising or falling edge.
        Use digital.lines to turn lines on or off and label them, and
        digital.thresholds for each group (±20 V, ttl = 1.4 V or ecl = -1.3 V).
        In one call, set a group's threshold there or with level_v, not both.
        Probe ratio is attenuation (10 for a 10× probe). The first change in
        a lease saves the setup. Compare requested with accepted, the read-back or "not read".
        Run reports acquisition state, stop_after the continuous mode setting.
        Use <instrument>_status for trigger state and its limitations."""
        worker = call.app.workers[self.unit.name]
        identity = worker.state.identity
        check_request(self, args, None if identity is None else identity.row)
        if args.empty():
            return ConfigureOut()
        # The exact cancel (Task 22): run false and nothing else, from the
        # parsed input alone.
        cancel = (
            args.run is False
            and not args.channels
            and args.digital is None
            and not any(
                section.model_dump(exclude_none=True)
                for section in (args.timebase, args.trigger, args.acquisition)
            )
        )

        def change(ctx: SequenceContext) -> ConfigureOut:
            with ctx.report_writes_on_error():
                arm = self._pending_arm if cancel else None
                if arm is not None and arm.generation != ctx.unit.generation:
                    # An arm from an earlier connection: lost, so the cancel
                    # ends it and sends only the stop it asks for.
                    lost = self.end_arm("reconnected", expected=arm) is arm
                    result = apply_changes(self, ctx, args)
                    if lost:
                        result.notes.append(
                            f"The pending arm was ended unsent: {RECONNECTED}."
                            " Only the stop asked for was sent; the arm's"
                            " trigger mode wasn't put back."
                        )
                    return result
                if arm is None:
                    return apply_changes(self, ctx, args)
                return self._cancel(ctx, args, arm)

        def check_model(ctx: SequenceContext) -> None:
            # Identification may have changed while the request waited.
            current = ctx.unit.identity
            if current is None:
                raise ToolError(
                    f"{self.unit.name} hasn't been identified", unit=self.unit.name
                )
            if current is not identity:
                check_request(self, args, current.row)

        result = await self.sequence_call(
            call,
            change,
            label="configure",
            deadline_s=SETUP_SEQUENCE_S + STATUS_SEQUENCE_S,
            writes=True,
            arm_permit="cancel" if cancel else None,
            before_framing=check_model,
        )
        # A recovery during error collection can change what is now running.
        if not worker.state.connected or worker.state.generation != result._generation:
            result.notes.append(
                "These settings were read before the connection changed. Check"
                f" {self.unit.name}_status for the current settings."
            )
        return result

    def stopped_single(self, generation: int) -> bool:
        """Whether we cut short a Single on this scope and have seen
        no complete acquisition since."""
        return self.stopped_single_generation == generation

    def completed_acquisition(self) -> None:
        """A new capture or fetch verified the Single it armed."""
        self._restored_channels.clear()
        self._restore_since = None
        self._forget_stop()

    def _forget_stop(self) -> None:
        self.stopped_single_generation = None
        self.stopped_single_wall = None
        self._stop_identity = None
        self._stop_reconnected = False
        self._unread_watch_count = False
        self._lease_mode_until = None
        self._stop_since = None

    def check_watch_count(self, ctx: SequenceContext) -> None:
        """Only the settled reply can retire the earlier stop, via observe_reply."""
        try:
            self.poll_acquisition_counter(ctx)
        except AmbiguousIO:
            self._unread_watch_count = True
            raise

    def check_stop_reset(self, ctx: SequenceContext) -> None:
        """On the first fetch after reconnecting, collect the usual final
        errors after the last transfer but before saving the warning."""
        if self._stop_reconnected:
            try:
                with ctx.cleanup():
                    for note in self.collect_errors(ctx):
                        ctx.note(note)
            finally:
                ctx.skip_error_collection()

    def _settle_counts(self, ctx: SequenceContext) -> None:
        """Apply a pending reset once we know the next query starts settled."""
        if self._settle_until is not None and ctx.clock() >= self._settle_until:
            self._settle_until = None
            if self._zero_pending:
                self._zero_pending = False
                for since in (self._stop_since, self._restore_since):
                    if since is not None:
                        since.zeroed()

    def observe_reply(self, ctx: SequenceContext, entry_id: str, reply: str) -> None:
        """Use existing setup and count reads, including configure read-back,
        both sides of a restore and counts during a refused transfer."""
        arm = self._pending_arm
        if arm is not None and arm.generation == ctx.unit.generation:
            arm.watch.observe_reply(entry_id, reply)
        if entry_id == IDN_ENTRY and self._stop_identity is not None:
            # The worker has already validated this identity against the bench.
            old, new = self._stop_identity, ctx.unit.identity
            unread = self._unread_watch_count
            self._unread_watch_count = False
            if (
                (ctx.authority is PROBE and not unread)
                or new is None
                or (old.row, old.serial) != (new.row, new.serial)
            ):
                self._forget_stop()
            elif not self.stopped_single(ctx.unit.generation):
                self.stopped_single_generation = ctx.unit.generation
                self._stop_reconnected = True
        if entry_id in {"common.esr", "events.all"}:
            # The register's power-on bit and event 401 describe the same
            # reset, which may predate a stop made on the new connection.
            if self._stop_reconnected or self._errors_generation == ctx.unit.generation:
                # Use the same whole-reply parsers as the family's read_errors.
                from beamfind.instruments.tek_mso2000 import _count, parse_events

                if entry_id == "common.esr":
                    register = _count(reply)
                    if register is not None and 128 <= register <= 255:
                        self._forget_stop()
                elif any(code == 401 for code, _ in parse_events(reply) or ()):
                    self._forget_stop()
            if entry_id == "events.all":
                self._errors_generation = ctx.unit.generation
                self._stop_reconnected = False
        if entry_id == "setup.read" and self._stopping is not None:
            # The automatic save immediately before this STOP names the
            # running Single's target. Never a previous save or a later NUMAVG.
            self._stopping.target = _setup_target(
                reply, self.capabilities.average_counts
            )
        if self._settle_until is not None:
            # A late reply can carry a count sampled just after STOP, before
            # the reset or the last Average constituent landed, or before a
            # put-back's zero. Once a reply has crossed the settle interval,
            # the *next* query is safe.
            self._settle_counts(ctx)
            return
        if entry_id != "acquire.numacq":
            return
        self._count_checked = True
        if not self._restored_channels and not self.stopped_single(ctx.unit.generation):
            return
        # As in the family's count hook (Prog 2-60).
        word = reply.strip(" \t\r\n")
        if (
            not re.fullmatch(r"\+?[0-9]+", word)
            or float(word) in self.capabilities.sentinels
        ):
            return
        try:
            count = int(word)
        except ValueError:
            return
        self.observe_count(ctx, count)

    def observe_lease_acquisition(
        self, ctx: SequenceContext, read: AcquisitionSettings
    ) -> None:
        """Pair a lease stop's count with the mode from this read-back."""
        if self._lease_mode_until is not None and read.numacq is not None:
            self.observe_count(ctx, read.numacq, target=_per_record(self, read))

    def observe_count(
        self, ctx: SequenceContext, count: int, *, target: int | None = None
    ) -> None:
        """A settled count read, offered to both watches (the evidence table
        above _Since). None is taken within a settle interval."""
        if self._settle_until is not None:
            return
        if self._restored_channels:
            if self._restore_since is None:
                self._restore_since = _Since()
            if self._restore_since.completed(count):
                self._restored_channels.clear()
                self._restore_since = None
        if not self.stopped_single(ctx.unit.generation):
            return
        if self._lease_mode_until is not None:
            if count == 0 and ctx.clock() >= self._lease_mode_until:
                # No constituent from before the lease STOP can still land.
                self._lease_mode_until = None
            elif target is None or count < target:
                return
        if self._stop_since is None:
            self._stop_since = _Since()
        if self._stop_since.completed(count):
            self._forget_stop()

    def _send_stop(
        self,
        ctx: SequenceContext,
        *,
        setup: str | None = None,
        observation: _StopObservation | None = None,
    ) -> _StopObservation:
        # One worker per unit. Scope the observation to the single write
        # sent by the family hook, including when its preparation fails.
        if observation is None:
            observation = _StopObservation()
        self._stopping = observation
        try:
            if setup is None:
                self.stop(ctx)
            else:
                # Before setup_send's check of the time left and its busy marker,
                # which must cover the identity read after the write whole.
                self._observe_stop(ctx, observation)
                self.setup_send(ctx, setup)
        finally:
            self._stopping = None
        return observation

    def _record_stop(
        self,
        ctx: SequenceContext,
        before: _StopObservation,
        running: bool | None,
        *,
        count: int | None = None,
        target: int | None = None,
    ) -> None:
        """A stop record for a confirmed stop of a running Single, its counts
        left from each source (the evidence table above _Since): the STOP's
        own SET? save's target, ``target`` (a capture's armed one, or the
        larger of configure's targets) and ``count`` (a Sample reset seen, or
        the count a restore kept, settled)."""
        if (
            before.running is True
            and before.stop_after == "sequence"
            and running is False
        ):
            assert before.at is not None
            sources: list[Iterable[int]] = [
                range(t) for t in (before.target, target) if t is not None
            ]
            if count is not None:
                sources.append((0, count))
            self.stopped_single_generation = ctx.unit.generation
            self.stopped_single_wall = before.wall
            self._stop_identity = ctx.unit.identity
            self._stop_reconnected = False
            self._lease_mode_until = None
            self._stop_since = _Since(*sources)
            settled = before.at + COUNT_SETTLE_S
            self._settle_until = max(self._settle_until or settled, settled)
            # A zero still to come may land before or after this STOP.
            self._zero_pending = False

    def record_lease_stop(
        self, ctx: SequenceContext, arm: PendingArm, at: float, wall: float
    ) -> None:
        """A stop record for the lease-end clean-up's STOP of ``arm``'s Single,
        sent at clock ``at`` and wall ``wall``, nothing read (the evidence table
        above _Since). An arm from an earlier connection records nothing."""
        if not arm.ready.reset_seen or arm.generation != ctx.unit.generation:
            return
        self.stopped_single_generation = ctx.unit.generation
        self.stopped_single_wall = wall
        self._stop_identity = ctx.unit.identity
        self._stop_reconnected = False
        self._stop_since = _Since((0,))
        settled = at + COUNT_SETTLE_S
        self._settle_until = max(self._settle_until or settled, settled)
        self._zero_pending = False
        # The watch cannot query the scope at lease end. Separate the STOP's
        # settle from the trigger-mode write that can zero the count.
        self.sleep(max(0.0, self._settle_until - ctx.clock()))
        self._lease_mode_until = ctx.clock() + COUNT_SETTLE_S

    def lease_stop_settled(self, ctx: SequenceContext) -> bool:
        """The STOP has settled but its trigger-mode put-back may still zero
        the count. The first state reply has crossed the STOP's interval."""
        return (
            self.stopped_single(ctx.unit.generation)
            and self._settle_until is None
            and self._lease_mode_until is not None
            and ctx.clock() < self._lease_mode_until
        )

    def set_acquisition_and_stop(
        self, ctx: SequenceContext, change: AcquisitionChange
    ) -> tuple[AcquisitionSettings, bool | None]:
        """Read the running target before changing it. Stop immediately after
        the writes, then verify the settings left on the stopped scope."""
        old = _per_record(self, self.acquisition_get(ctx))
        self.acquisition_write(ctx, change)
        before = self._send_stop(ctx)
        running = self.running(ctx)
        target = old
        try:
            read = self.acquisition_get(ctx)
            new = _per_record(self, read)
            # Both ranges start at zero, so the larger includes the other.
            if new is not None and (old is None or new > old):
                target = new
        finally:
            # Even a lost read-back must leave the confirmed stop on record.
            self._record_stop(ctx, before, running, target=target)
        return read, running

    def stop_and_check(
        self,
        ctx: SequenceContext,
        *,
        count: int | None = None,
        target: int | None = None,
    ) -> tuple[bool | None, bool | None]:
        """Return whether the scope was running immediately before and after
        STOP. ``count`` and ``target``: the caller's evidence of the Single's
        counts left (``_record_stop``)."""
        before = self._send_stop(ctx)
        running = self.running(ctx)
        arm = self._pending_arm
        if (
            self._arm_permit == "cancel"
            and arm is not None
            and arm.generation == ctx.unit.generation
            and arm.ready.reset_seen
        ):
            # scope_arm verifies a Sample reset. Like a capture timeout, a
            # confirmed interruption cannot have added a constituent.
            count = 0
        self._record_stop(ctx, before, running, count=count, target=target)
        return before.running, running

    @tool(
        name="capture",
        title="Save a scope recording",
        effect=Effect.CONFIGURE,
        always_load=True,
    )
    async def capture(self, call: CallContext, args: CaptureIn) -> CaptureOut:
        """Save a new or on-screen recording and leave the scope stopped.
        By default, take a new Single in Sample or Average and save the requested
        channels, turning them on as needed. Name D0 to D15 for digital lines, or
        "digital" for every line that is on. Wait up to timeout_s (default 10 s)
        after the pre-trigger fill. With no trigger, fail unless if_no_trigger
        is force. Use timeout_s=0 with force to sample now. Returns summaries
        and previews. Use capture_window for samples. Digital lines are saved
        together in digital.bin, one little-endian 16-bit word per sample with Dn
        as bit n, and their changes in digital-changes.csv. The bits of lines not
        asked for mean nothing. The result gives both paths on the machine
        running Beamfind. With record="on_screen", read already enabled channels
        or lines on a stopped scope."""
        unit = self.unit.name
        on_screen = args.record == "on_screen"
        if on_screen and (args.timeout_s is not None or args.if_no_trigger is not None):
            raise ToolError(
                'omit timeout_s and if_no_trigger with record="on_screen"', unit=unit
            )
        store = call.app.capture_store
        if store is None:
            raise ToolError("the capture store is unavailable", unit=unit)
        check_model = self._channels_check(args.channels)

        def take(ctx: SequenceContext) -> CaptureOut:
            try:
                capture = capture_on_screen if on_screen else capture_new
                return capture(self, ctx, args, store, call.session.public_id)
            except (OSError, StoreRefused) as error:
                raise ToolError(
                    f"capture store failure ({error})", unit=unit
                ) from error

        await self._prune(call, store)
        return await self.sequence_call(
            call,
            take,
            label="capture",
            deadline_s=MAX_SECONDS,
            writes=True,
            before_framing=check_model,
        )

    @tool(
        name="arm", title="Set the scope to wait for a trigger", effect=Effect.CONFIGURE
    )
    async def arm(self, call: CallContext, args: ArmIn) -> ArmOut:
        """Set the scope to wait for a trigger, enabling requested channels as needed.
        Start a new Sample Single on those channels, which can include D0 to D15,
        or "digital" for the lines on now. Cause the transient only after this
        call returns with the scope waiting for its trigger. Refused if the
        source is already triggering. READY must hold for half a second, so a
        source triggering more than about twice a second is refused. Take the
        record with <instrument>_fetch. Until then, you can take screenshots with
        <instrument>_screenshot or cancel the arm with <instrument>_configure
        and {"run": false} alone. Other writes are refused. The arm lasts only as
        long as the session's lease on the scope."""
        unit = self.unit.name
        store = call.app.capture_store
        if store is None:
            raise ToolError("the capture store is unavailable", unit=unit)
        session = call.authority.session
        if session is None:
            raise ToolError("an arm needs a session to fetch it", unit=unit)
        check_model = self._channels_check(args.channels)
        made: list[PendingArm] = []

        def take(ctx: SequenceContext) -> ArmOut:
            try:
                out, pending = arm_new(
                    self,
                    ctx,
                    args,
                    store,
                    session_key=session,
                    session_public_id=call.session.public_id,
                )
            except (OSError, StoreRefused) as error:
                raise ToolError(
                    f"capture store failure ({error})", unit=unit
                ) from error
            # Set here, so the guard holds from the sequence's end; published
            # only once the call's lease is known below. Watched from here too,
            # whatever then becomes of the call (cancelled even before this
            # returns): its first poll, this worker's own item, can only follow
            # this item's end, which gives up the claim and sets its lease.
            self._set_arm(pending)
            made.append(pending)
            self._start_watch(call, pending)
            return out

        await self._prune(call, store)
        try:
            out = await self.sequence_call(
                call,
                take,
                label="arm",
                deadline_s=MAX_SECONDS,
                writes=True,
                before_framing=check_model,
            )
        except BaseException as error:
            # The sequence's end failed after the arm (its error collection, or
            # the call cancelled): nothing can be awaited here. An arm still
            # current stays, guarded and watched (from take), for a fetch, a
            # cancel or its lease's end to end; one that isn't is ended unsent.
            if made:
                if self._publish(call, made[0]) or self._keep(call, made[0]):
                    error.add_note(ARM_KEPT.format(unit=unit))
                elif self.end_arm("unpublished", expected=made[0]) is made[0]:
                    error.add_note(f"{ARM_UNPUBLISHED}. {MAY_BE_ARMED}.")
            raise
        pending = made[0]
        await self._publish_arm(call, pending)
        out.armed_wall = pending.armed_wall
        return out

    def _publish(self, call: CallContext, pending: PendingArm) -> bool:
        """Record ``pending`` as it stands once ``<unit>_arm``'s sequence is over,
        its claim given up and its automatic lease set, if the connection it ran
        on is still current and its session holds the lease: the lease epoch
        and ``armed_wall`` are taken now. Whether it was."""
        unit = self.unit.name
        if not (
            self._arm_current(call, pending)
            and self.services.holds_lease(unit, pending.session_key)
        ):
            return False
        with self._arm_lock:
            if self._pending_arm is not pending:
                return False
            pending.lease_epoch = self.services.lease_epoch(unit)
            pending.armed_wall = self.services.wall()
        return True

    def _keep(self, call: CallContext, pending: PendingArm) -> bool:
        """For a call that failed or was cancelled after its arm: keep
        ``pending`` while its connection is current and no other lease or claim
        has begun since the arm (its epoch unchanged), as while the worker still
        holds this call's claim. Its lease epoch stays the claim's, which the
        automatic lease keeps; a claim given up without one leaves the arm to
        end as lost. Whether it was kept."""
        unit = self.unit.name
        if not self._arm_current(call, pending):
            return False
        with self._arm_lock:
            if (
                self._pending_arm is not pending
                or self.services.lease_epoch(unit) != pending.lease_epoch
            ):
                return False
            pending.armed_wall = self.services.wall()
        return True

    def _arm_current(self, call: CallContext, pending: PendingArm) -> bool:
        state = call.app.workers[self.unit.name].state
        return (
            state.connected
            and state.health is Health.OK
            and state.generation == pending.generation
        )

    async def _publish_arm(self, call: CallContext, pending: PendingArm) -> None:
        """Publish the arm (``_publish``). Otherwise nothing is recorded: the
        scope is stopped and its mode put back if the connection still allows,
        and the call refuses."""
        unit = self.unit.name
        if self._publish(call, pending):
            return
        current = self._arm_current(call, pending)
        if self.end_arm("unpublished", expected=pending) is not pending:
            raise ToolError(
                f"{ARM_UNPUBLISHED}: it ended (fetched, cancelled or lost) before"
                " the call returned",
                unit=unit,
            )
        if not current:
            raise ToolError(f"{ARM_UNPUBLISHED}. {MAY_BE_ARMED}", unit=unit)

        def clean(ctx: SequenceContext) -> bool | None:
            if ctx.unit.generation != pending.generation:
                raise ToolError(f"{ARM_UNPUBLISHED}. {MAY_BE_ARMED}", unit=unit)
            return self._put_back(ctx, pending.trigger_mode_to_restore, stop=True)

        mode = pending.trigger_mode_to_restore
        try:
            running = await self.sequence_call(
                call,
                clean,
                label="arm clean-up",
                deadline_s=SETUP_SEQUENCE_S,
                writes=True,
            )
        except ToolError as error:
            raise ToolError(
                f"{ARM_UNPUBLISHED}, and its clean-up failed ({error.what})."
                f" {MAY_BE_ARMED}",
                unit=unit,
            ) from error
        if running is False:
            raise ToolError(
                f"{ARM_UNPUBLISHED}: the scope was stopped and its trigger mode put"
                f" back ({mode})",
                unit=unit,
            )
        read = "unreadable" if running is None else "still running"
        raise ToolError(
            f"{ARM_UNPUBLISHED}: a STOP was sent but the scope wasn't confirmed"
            f" stopped (its run state read {read}); its trigger mode was put back"
            f" ({mode}), and it may still be running",
            unit=unit,
        )

    @tool(
        name="fetch",
        title="Get the pending scope recording",
        effect=Effect.CONFIGURE,
    )
    async def fetch(self, call: CallContext, args: FetchIn) -> CaptureOut:
        """Get the scope recording requested earlier, waiting for a trigger if needed.
        Use this session's pending <instrument>_arm. Wait up to timeout_s
        (default 10 s) from this call for its trigger. With no trigger,
        fail unless if_no_trigger is force. If the stimulus call is still
        running or the fetch needs over 120 s, Beamfind refuses the fetch
        before any I/O and keeps the arm pending. Otherwise, the fetch stops
        the scope, restores its trigger mode and ends the arm even on failure.
        Returns summaries and previews, as <instrument>_capture does."""
        unit = self.unit.name
        # The timeout counts from here, before the prune and the queue.
        arrived = call.app.monotonic()
        store = call.app.capture_store
        if store is None:
            raise ToolError("the capture store is unavailable", unit=unit)
        session = call.authority.session
        # The session's last stimulus elsewhere since the arm (Task 23).
        stimulus: list[tuple[str, float, str] | None] = []

        def check_arm(ctx: SequenceContext) -> None:
            arm = self._pending_arm
            if arm is None or arm.session_key != session:
                raise ToolError(
                    "no pending arm for this session",
                    unit=unit,
                    next_step=f"arm with {unit}_arm first",
                )
            # First, from one look: a call of the session's still running on
            # another unit may have sent its stimulus, unstamped yet.
            running, last = self.services.stimulus_snapshot(
                arm.session_key, unit, arm.armed_wall
            )
            if running:
                raise ToolError(
                    f"{running[0][1]} is still running; fetch again once it returns."
                    " The arm is still pending",
                    unit=unit,
                )
            stimulus.append(last)
            plan = dataclasses.replace(arm.plan, timeout_s=args.timeout_s)
            try:
                seconds = plan.check_fetch(unit)
            except ToolError as error:
                raise ToolError(
                    f"{error.what}; the arm is still pending: a fetch with a"
                    f' shorter timeout, or {unit}_configure with {{"run": false}},'
                    " ends it",
                    unit=unit,
                ) from error
            # The worker admitted this call with the ceiling. Charge the fetch's
            # own time, beginning before HEADer OFF.
            ctx.deadline -= MAX_SECONDS - seconds

        def take(ctx: SequenceContext) -> CaptureOut:
            arm = self._pending_arm
            assert arm is not None
            # A lost arm's fetch only cleans up. Its lease ended, the clean-up's
            # writes are this call's new lease's first, so the setup is kept
            # before them as for any other (Design 8).
            lost = self._arm_lost(ctx, arm)
            try:
                return fetch_new(
                    self,
                    ctx,
                    arm,
                    args,
                    store,
                    refusal=lost,
                    arrived=arrived,
                    stimulus=stimulus[-1],
                )
            except (OSError, StoreRefused) as error:
                raise ToolError(
                    f"capture store failure ({error})", unit=unit
                ) from error
            finally:
                self.end_arm(lost or "fetched")
                if ctx.transport is not None and ctx.transport.poisoned:
                    ctx.note(
                        f"The pending arm ended ({unit} was quarantined): nothing"
                        " more was sent to it, so the scope may still be armed in"
                        " Normal trigger mode."
                    )

        await self._prune(call, store)
        return await self.sequence_call(
            call,
            take,
            label="fetch",
            deadline_s=MAX_SECONDS,
            writes=True,
            arm_permit="fetch",
            before_framing=check_arm,
        )

    def _channels_check(self, channels: list[str]) -> Callable[[SequenceContext], None]:
        """A ``before_framing`` check that the identified model has ``channels``."""
        unit = self.unit.name

        def check_model(ctx: SequenceContext) -> None:
            identity = ctx.unit.identity
            if identity is None:
                raise ToolError(f"{unit} hasn't been identified", unit=unit)
            row = identity.row
            for ch in channels:
                # "digital" means the lines that are on, so any line will do.
                first, name = ("D0", "digital lines") if ch == "digital" else (ch, ch)
                if row.source_number(first) is None:
                    raise ToolError(f"{row.idn_model} has no {name}", unit=unit)

        return check_model

    async def _prune(self, call: CallContext, store: CaptureStore) -> None:
        try:
            await anyio.to_thread.run_sync(
                store.prune, limiter=call.app.capture_read_limiter
            )
        except (OSError, StoreRefused) as error:
            raise ToolError(
                f"couldn't prune saved captures ({error})", unit=self.unit.name
            ) from error

    @tool(name="screenshot", title="Read the scope's screen", effect=Effect.CONFIGURE)
    async def screenshot(
        self, call: CallContext, args: ScreenshotArgs
    ) -> ScreenshotOut:
        """Return a PNG image of the scope's screen, even while the scope is armed.
        Read the run and trigger states just before taking it. The trigger
        state can be stale and means nothing while stopped. Temporarily select
        PNG and turn off the ink saver if needed. put_back lists each verified
        change as [original, temporary]. The image isn't saved."""
        if not self.supports("screen_image"):
            raise ToolError(self._absent("screen_image"), unit=self.unit.name)

        def take(ctx: SequenceContext) -> ScreenshotOut:
            with ctx.report_writes_on_error():
                image = self.screen_image(ctx)
                if not image.put_back_ok:
                    raise ToolError(
                        "couldn't confirm the original image settings were restored",
                        unit=self.unit.name,
                    )
            result = ScreenshotOut(
                taken_wall=image.taken_wall,
                running=image.running,
                trigger_state=image.trigger_state,
                bytes=len(image.png),
                put_back=image.changed,
            )
            result.attach_image(image.png, "image/png")
            return result

        return await self.sequence_call(
            call,
            take,
            label="screenshot",
            deadline_s=SETUP_SEQUENCE_S,
            writes=True,
            arm_permit="screenshot",
        )

    # Setup tools

    @tool(
        name="setup_snapshot",
        title="Save the scope's setup on the lab machine",
        effect=Effect.PASSIVE,
        read_only=False,
    )
    async def setup_snapshot(
        self, call: CallContext, args: SetupSnapshotArgs
    ) -> SetupSnapshotOut:
        """Save a copy of the scope's full setup on the lab machine.
        Read it with SET? (about 3 s), save it under a new ID with the reason
        "asked for" and return its record. This writes only to Beamfind's store.
        It changes nothing on the scope, takes no lease and never touches the
        scope's own setup slots. Beamfind also saves the setup automatically
        before the first change in each lease. <instrument>_setup_list lists
        the saved setups."""
        self._needs_setups()
        # The result is built in the sequence, so the worker's notes reach it.
        return await self.sequence_call(
            call,
            self._snapshot,
            label="setup_snapshot",
            deadline_s=SETUP_SEQUENCE_S,
            writes=False,
        )

    @tool(
        name="setup_list",
        title="List saved setups for this scope",
        effect=Effect.PASSIVE,
    )
    async def setup_list(self, call: CallContext, args: SetupListArgs) -> SetupListOut:
        """List the setups saved on the lab machine for this scope, newest first.
        Each entry gives the ID, model, firmware, time read, session, size
        and reason ("before the first change" for an automatic save before
        the first change in a lease, or "asked for"). Reads only Beamfind's
        store, not the scope."""
        unit = self.unit.name
        try:
            # The disk reads' own threads (``App.disk_read_limiter``): a stalled
            # disk never holds a default thread, which a turn-off needs.
            records = await anyio.to_thread.run_sync(
                self.setups.list, unit, limiter=call.app.disk_read_limiter
            )
        except StoreRefused as e:
            raise ToolError(f"couldn't list {unit}'s setups: {e}", unit=unit) from e
        return SetupListOut(unit=unit, setups=[SetupInfo.of(r) for r in records])

    def _needs_setups(self) -> None:
        if not self.supports("setup_text"):
            raise ToolError(
                f"{self.unit.name} ({self.family_label}) can't read its setup:"
                f" {self._absent('setup_text')}",
                unit=self.unit.name,
            )

    def _snapshot(self, ctx: SequenceContext) -> SetupSnapshotOut:
        try:
            return SetupSnapshotOut(
                setup=SetupInfo.of(self._save_setup(ctx, "asked for"))
            )
        except SetupUncertain as e:
            raise ToolError(
                f"read {self.unit.name}'s setup and kept it as {e.record.id}, but"
                f" {e.uncertainty}",
                unit=self.unit.name,
                next_step=(
                    f"{e.record.id} is listed and can be used; check the state"
                    " directory's disk"
                ),
            ) from e
        except (StoreRefused, OSError) as e:
            raise ToolError(
                f"read {self.unit.name}'s setup, but couldn't keep it ({e})",
                unit=self.unit.name,
                next_step="check the state directory's disk, then call again",
            ) from e

    @tool(
        name="setup_restore",
        title="Restore a saved scope setup",
        effect=Effect.CONFIGURE,
    )
    async def setup_restore(
        self, call: CallContext, args: SetupRestoreArgs
    ) -> SetupRestoreOut:
        """Save the current scope setup and restore a saved one, asking the scope to stop.
        Use only a setup saved automatically or by <instrument>_setup_snapshot
        on the same model and firmware. Beamfind saves the current setup
        with the reason "asked for" and returns that record as replaced.
        Restoring the setup puts back earlier settings as far as the
        scope allows. Channel offsets can be clipped. Notes warn when saved
        values differ from the readings after restore. Every header is checked
        before anything is sent. The setup requests a stop, an unlocked panel
        and aliases off. Check running after the restore. The scope may still
        be running or its state may be unknown. On the bench, a scope already
        stopped kept the record on screen when the restore sent its run state
        stopped. The scope is silent about 11 s afterwards. Reports each setting
        that differs, or that wasn't read, as read before and after ("not read",
        or "doesn't apply" for a setting with no value on that side, such as
        an edge trigger's level on LINE)."""
        self._needs_setups()
        unit = self.unit.name
        setup_id = args.setup_id

        def load() -> tuple[SetupRecord, LearnCheck]:
            record, text = self.setups.get(setup_id)
            return record, self.learn_check(text)

        try:
            # The disk reads' own threads (``App.disk_read_limiter``), as in
            # setup_list; the header list is read here too, on the first check.
            record, check = await anyio.to_thread.run_sync(
                load, limiter=call.app.disk_read_limiter
            )
        except (StoreRefused, OSError, ValueError) as e:
            raise ToolError(
                f"couldn't read setup {setup_id} ({e}); nothing was sent",
                unit=unit,
                next_step=f"{unit}_setup_list lists the setups kept",
            ) from e
        if record.unit != unit:
            raise ToolError(
                f"setup {setup_id} was kept from {record.unit}, not {unit};"
                " nothing was sent",
                unit=unit,
                next_step=f"{unit}_setup_list lists {unit}'s setups",
            )
        if not check.ok:
            raise ToolError(
                f"setup {setup_id} can't be restored: {check.problem}; nothing was"
                " sent",
                unit=unit,
                next_step=(
                    f"restore another of {unit}'s setups ({unit}_setup_list), or"
                    f" set the scope with {unit}_configure"
                ),
            )
        worker = call.app.workers[unit]
        identity = worker.state.identity
        if identity is not None:  # else checked once identified
            self._check_origin(record, identity)

        def check_origin(ctx: SequenceContext) -> None:
            # Identification may have changed while the request waited.
            self._check_origin(record, ctx.unit.identity)

        def restore(ctx: SequenceContext) -> SetupRestoreOut:
            return self._restore(ctx, record, check)

        deadline = RESTORE_SEQUENCE_S
        if identity is not None and not identity.row.digital_channels:
            deadline = min(deadline, ANALOG_RESTORE_S)
        result = await self.sequence_call(
            call,
            restore,
            label="setup_restore",
            deadline_s=deadline,
            writes=True,
            before_framing=check_origin,
        )
        if not worker.state.connected or worker.state.generation != result._generation:
            result.notes.append(
                "These settings were read before the connection changed. Check"
                f" {unit}_status for the current settings."
            )
        return result

    def _check_origin(self, record: SetupRecord, identity: Identity | None) -> None:
        """Refuse a setup kept from another model or firmware than the scope
        identified now: the learn string's headers and ranges are the
        firmware's."""
        unit = self.unit.name
        if identity is None:
            raise ToolError(f"{unit} hasn't been identified", unit=unit)
        model, firmware = identity.row.idn_model, identity.firmware
        if (record.model, record.firmware) != (model, firmware):
            raise ToolError(
                f"setup {record.id} was kept from a {record.model} with firmware"
                f" {record.firmware}, and {unit} is now a {model} with firmware"
                f" {firmware}; nothing was sent",
                unit=unit,
                next_step=(
                    f"restore a setup kept from this scope as it is now"
                    f" ({unit}_setup_list), or set it with {unit}_configure"
                ),
            )

    def _restore_warnings(
        self, ctx: SequenceContext, check: LearnCheck, after: ScopeStatus
    ) -> list[str]:
        """Compare the family's readable setup targets with the restored settings."""
        return []

    def _restore(
        self, ctx: SequenceContext, record: SetupRecord, check: LearnCheck
    ) -> SetupRestoreOut:
        body = check.body
        assert body is not None
        unit = self.unit.name
        before = self._status(ctx, restoring=True)
        # One SET? for both saves: what this restore replaces, for replay,
        # then, on the lease's first write, its automatic save, last before the
        # send as for every write (so a refused save keeps no automatic one).
        text = self.setup_text(ctx)
        try:
            replaced = self._save_setup(ctx, "asked for", text)
        except SetupUncertain as e:
            raise ToolError(
                f"read {unit}'s setup and kept it as {e.record.id}, but"
                f" {e.uncertainty}, so setup {record.id} wasn't sent;"
                f" {unchanged(ctx)}",
                unit=unit,
                next_step="check the state directory's disk, then call again",
            ) from e
        except (StoreRefused, OSError) as e:
            raise ToolError(
                f"read {unit}'s setup, but couldn't keep it ({e}), so setup"
                f" {record.id} wasn't sent; {unchanged(ctx)}",
                unit=unit,
                next_step="check the state directory's disk, then call again",
            ) from e
        self._prepare_write(ctx, text)
        undo = (
            f"Setup {record.id} may have been sent, and {unit}'s settings weren't"
            f" read back after it (not read). Setup {replaced.id} holds what it"
            " replaced. Replaying it puts the earlier settings back as far as the"
            " scope allows. Channel offsets can be clipped."
        )
        at_stop = _StopObservation()
        # A restore can cancel a zero still to come (the evidence table).
        self._zero_pending = False
        try:
            self._send_stop(ctx, setup=body, observation=at_stop)
            assert at_stop.at is not None
            # The count kept is evidence only if read settled after the write
            # (the bench's restore silence is far longer than that).
            settled = ctx.clock() >= at_stop.at + COUNT_SETTLE_S
            after = self._status(ctx, restoring=True)
            warnings = self._restore_warnings(ctx, check, after)
            count = after.acquisition.numacq if settled else None
            self._record_stop(ctx, at_stop, after.running, count=count)
        except BaseException as e:
            if ctx.wrote:
                self._remember_restored_channels(before, None, at_stop, None)
                e.add_note(undo)
            raise
        self._remember_restored_channels(before, after, at_stop, count)
        if (
            after.trigger.type in ("pattern", "state", "logic")
            and after.digital is not None
        ):
            warnings.append(LOGIC_NOTE)
        result = SetupRestoreOut(
            restored=SetupInfo.of(record),
            replaced=SetupInfo.of(replaced),
            changed=_changes(before, after),
            running=after.running,
            trigger_state=after.trigger_state,
            notes=[_record_note(unit, before, at_stop, after), *warnings],
        )
        result._generation = after._generation
        return result

    def _remember_restored_channels(
        self,
        before: ScopeStatus,
        after: ScopeStatus | None,
        at_stop: _StopObservation,
        count: int | None,
    ) -> None:
        """A newly selected channel can return a waveform from an older
        record (bench, 2026-12-13). Another restore needn't replace it. A
        restore that stops a running acquisition can leave any channel's
        waveform from an earlier one, so it refuses every channel; so does
        one whose run state before the write is unread. One transfer carries
        every digital line, so if all of them read off before and the restore may
        have turned one on, it refuses them all, as change_line does. The restore
        watch starts from ``count``, the count it kept read settled, if any."""
        unseen = " and no later acquisition has been observed"
        turned_on = {}
        current = after.inputs() if after is not None else {}
        for ch, channel in before.inputs().items():
            enabled = current[ch].enabled if ch in current else None
            if channel.enabled is not True and enabled is not False:
                action = (
                    "turned on"
                    if channel.enabled is False and enabled is True
                    else "may have turned on"
                )
                turned_on[ch] = f"a setup restore {action} {ch}"
                self._restored_channels[ch] = turned_on[ch] + unseen
            elif at_stop.running is not False:
                stopped = "stopped" if at_stop.running else "may have stopped"
                self._restored_channels[ch] = (
                    f"a setup restore {stopped} a running acquisition, so {ch} may"
                    f" hold an earlier record's data,{unseen}"
                )
        lines = before.digital.lines if before.digital is not None else {}
        first = next((line for line in lines if line in turned_on), None)
        if first is not None and all(read.enabled is False for read in lines.values()):
            why = (
                f"every digital line was off until {turned_on[first]},{unseen}. The"
                " record's channels can still be read, unless the restore affected them"
                " too, and a new capture overwrites it"
            )
            self._restored_channels.update(dict.fromkeys(lines, why))
        self._restore_since = _Since() if count is None else _Since((0, count))

    def check_restored_channel(self, ch: str) -> None:
        if ch in self._restored_channels:
            raise ToolError(
                self._restored_channels[ch],
                unit=self.unit.name,
                next_step="take a new capture",
            )


def _record_note(
    unit: str, before: ScopeStatus, at_stop: _StopObservation, after: ScopeStatus
) -> str:
    """Whether the record on screen is the one from before the restore. The bench
    showed it kept only for a scope stopped before a restore that sent its run
    state stopped (2026-12-13), so it is said kept only when the scope read
    stopped before, just before the setup was sent (``at_stop``) and after, and
    then only if there is one: a scope that has acquired nothing since power-on
    reads stopped too. A scope acquiring before it, a Single waiting for its
    trigger included, may have had its acquisition cut short; one started at the
    panel while the setup was read and kept, too."""
    stopped = before.running is False and at_stop.running is False
    if stopped and after.running is False:
        return (
            "If a record was on screen, it was kept: the scope read stopped before"
            " the restore and after it, and the setup's run state was sent stopped"
            " (bench, 2026-12-13)."
        )
    said = []
    if before.running is None:
        said.append(f"{unit}'s run state wasn't read before the restore")
    elif before.running:
        said.append(
            f"{unit} read running before the restore (a Single waiting for its"
            " trigger reads running too)"
        )
    elif at_stop.running is None:
        said.append(
            f"{unit} read stopped before the restore, but its run state wasn't read"
            " just before the setup was sent"
        )
    elif at_stop.running:
        said.append(
            f"{unit} read stopped before the restore, but running just before the"
            " setup was sent (a Single waiting for its trigger reads running too)"
        )
    its = "its" if said else f"{unit}'s"
    if after.running is None:
        said.append(
            f"{its} run state wasn't read after the restore, which sends it stopped"
        )
    elif after.running:
        said.append(
            f"{its} run state read back as running after the restore, which sends"
            " it stopped"
        )
    return (
        f"{'; '.join(said)}, so whether the record on screen is the one from"
        " before isn't known."
    )


def _settings(status: ScopeStatus) -> dict[str, object]:
    """Flatten the settings, leaving out the moving acquisition counter.
    A known non-edge type rules out all edge fields. A known non-channel
    edge source rules out only the level. Unread values stay unknown."""
    flat: dict[str, object] = {}
    inputs = status.inputs()
    for ch, settings in inputs.items():
        for f in dataclasses.fields(settings):
            flat[f"{ch}.{f.name}"] = getattr(settings, f.name)
    for name, part in (
        ("timebase", status.timebase),
        ("trigger", status.trigger),
        ("acquisition", status.acquisition),
    ):
        for f in dataclasses.fields(part):
            flat[f"{name}.{f.name}"] = getattr(part, f.name)
    del flat["acquisition.numacq"]
    if status.trigger.type != "edge":
        for f in ("source", "slope", "level_v"):
            flat[f"trigger.{f}"] = None if status.trigger.type is None else DOESNT_APPLY
    else:
        source = status.trigger.source
        if (
            source is not None
            and source not in inputs
            and status.trigger.level_v is None
        ):
            flat["trigger.level_v"] = DOESNT_APPLY
    if status.digital is not None:
        kind = status.trigger.type
        if kind not in ("pattern", "state"):
            missing = None if kind in (None, "logic") else DOESNT_APPLY
            for field in ("pattern", "when", "clock"):
                flat[f"trigger.{field}"] = missing
        elif kind == "pattern":
            flat["trigger.clock"] = DOESNT_APPLY
        else:
            flat["trigger.when"] = DOESNT_APPLY
    return flat


def _changes(before: ScopeStatus, after: ScopeStatus) -> list[SettingChange]:
    """Each setting that reads differently after than before, or wasn't read
    after. Unknown is "not read". Settings inapplicable on both sides
    drop out as unchanged."""
    old, new = _settings(before), _settings(after)
    changes = []
    for name in sorted(old.keys() | new.keys()):
        was, now = old.get(name), new.get(name)
        if now is None or was != now:
            changes.append(
                SettingChange(
                    setting=name,
                    before=NOT_READ if was is None else was,
                    after=NOT_READ if now is None else now,
                )
            )
    return changes


def _check_permit(arm_permit: object) -> None:
    if arm_permit is not None and arm_permit not in ARM_PERMITS:
        raise ValueError(
            f"an arm permit is one of {', '.join(map(repr, ARM_PERMITS))} or None,"
            f" not {arm_permit!r}"
        )


class StatusArgs(ToolInput):
    pass


class ScopeStatus(ToolResult):
    """The scope's current readings and latest saved records."""

    _generation: int = PrivateAttr()
    model: str
    firmware: str
    health: Health
    notices: list[str]
    running: bool | None
    trigger_state: TriggerState
    channels: dict[str, ChannelSettings]
    digital: DigitalSettings | None = Field(
        None, exclude_if=lambda value: value is None
    )
    timebase: Timebase
    trigger: TriggerSettings | LogicSettings
    acquisition: AcquisitionSettings
    last_capture_id: str | None
    saved_setup_id: str | None
    outputs: list[str]
    pending_arm: ArmView | None

    def inputs(self) -> dict[str, ChannelSettings | LineSettings]:
        """Physical inputs for the change list and the on-screen record check."""
        return self.channels | (self.digital.lines if self.digital else {})

    @field_serializer("trigger")
    def _trigger_fields(self, trigger: TriggerSettings) -> dict:
        """Show only active trigger fields, keeping unread values as null."""
        fields = dataclasses.asdict(trigger)
        if trigger.type != "edge":
            for name in ("source", "slope", "level_v"):
                del fields[name]
        if trigger.type == "state":
            del fields["when"]
        elif trigger.type == "pattern":
            del fields["clock"]
        return fields


class ScreenshotArgs(ToolInput):
    pass


class ScreenshotOut(ToolResult):
    """The screen, with each setting put back as (original, temporary)."""

    taken_wall: float
    running: bool
    trigger_state: TriggerState
    bytes: int
    put_back: dict[str, tuple[str, str]]


class SetupSnapshotArgs(ToolInput):
    pass


class SetupListArgs(ToolInput):
    pass


class SetupInfo(BaseModel):
    """A kept setup's record (``SetupRecord``)."""

    id: str
    unit: str
    model: str
    firmware: str
    taken_wall: float
    session_public_id: str | None
    reason: SetupReason
    bytes: int

    @classmethod
    def of(cls, record: SetupRecord) -> SetupInfo:
        return cls(**dataclasses.asdict(record))


class SetupSnapshotOut(ToolResult):
    """The setup just kept."""

    setup: SetupInfo


class SetupListOut(ToolResult):
    """The scope's saved setups, newest first."""

    unit: str
    setups: list[SetupInfo]


class SetupRestoreArgs(ToolInput):
    setup_id: str


class SettingChange(BaseModel):
    """A setting as read before a restore and after it ("not read": unknown)."""

    setting: str
    before: bool | int | float | str
    after: bool | int | float | str


class SetupRestoreOut(ToolResult):
    """The setup restored, the one kept of what it replaced, each setting that
    reads differently afterwards or wasn't read, and the run and trigger state as
    read back."""

    _generation: int = PrivateAttr()
    restored: SetupInfo
    replaced: SetupInfo
    changed: list[SettingChange]
    running: bool | None
    trigger_state: TriggerState


def _is_default(cls: type, hook: str) -> bool:
    return inspect.getattr_static(cls, hook) is vars(ScopeDriver)[hook]


def _check_hook(
    cls: type,
    name: str,
    hook: str,
    positional: tuple[str, ...],
    keywords: tuple[str, ...],
) -> None:
    """A scope hook is a plain, sync method that takes ``positional`` after self,
    then ``keywords``."""
    value = inspect.getattr_static(cls, hook)
    where = f"{name}.{hook}"
    if not isinstance(value, FunctionType):
        raise TypeError(f"{where} must be a plain method, not {value!r}")
    if (
        inspect.iscoroutinefunction(value)
        or inspect.isasyncgenfunction(value)
        or inspect.isgeneratorfunction(value)
    ):
        raise TypeError(
            f"{where} runs on the worker's thread and returns a plain value: it"
            " can't be async or a generator"
        )
    signature = inspect.signature(value, annotation_format=Format.FORWARDREF)
    try:
        signature.bind(None, *[None] * len(positional), **dict.fromkeys(keywords))
    except TypeError:
        shape = ", ".join(
            ("self", *positional, *(["*"] if keywords else []), *keywords)
        )
        raise TypeError(f"{where} must take ({shape}), not {signature}") from None
