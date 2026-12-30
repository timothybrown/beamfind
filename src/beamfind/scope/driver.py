"""What every scope is held to and what they share: ``DigitalScope`` (Design 6).

    ScopeDriver                  the services, the frame of each sequence and the
                                 lease's rules (``base``)
    └─ DigitalScope              status, the screenshot, the frame of a change of
                                 settings, how a recording's channels are kept
       └─ CountingScope          one whose acquisition counter shows that a record is
                                 new: configure, capture, arm, fetch and saved setups
                                 (``counting``)

Built on Plan 1 Redux's names, as merged: ``beamfind.instruments.base.ModelRow``
(``idn_maker``, ``idn_model``, ``pid``, ``name_seen``, ``bench_checked``; frozen,
subclassed here as ``ScopeModelRow``), ``Identity`` (``row``, ``serial``,
``firmware``), the driver's table ``Driver.models`` (a tuple of rows, looked up with
``row_for``, ``rows_for_pid`` and ``pids``), ``Driver.vid``, the classmethods
``parse_firmware`` and ``untested``, ``row_problem``, ``check_identity``, and the
untested notice's ``family_label``, ``checked_text`` and ``untested_sentence``.

``DigitalScope`` names no model, so the loader never loads it alone: a family, such
as Tek's MSO/DPO2000, subclasses it, names its model, gives its model table (one
``ScopeModelRow`` per model) and its ``capabilities`` (``ScopeCapabilities``), and
implements the hooks.

- **Hooks** are plain sync methods. Those that talk to the scope take the
  ``SequenceContext`` first. Those every family needs are abstract. The digital
  lines' hooks raise ``Unsupported`` by default: only a model with digital lines
  needs them.
- **Read-backs never guess.** A hook returns None (or ``"unknown"``) for a reply in
  none of the family's known forms: "not read". Where a wait loop reads the run
  state or the trigger state (``poll_running``, ``poll_trigger_state``), such a reply
  is ambiguous I/O instead: the class poisons the transport, so nothing more is sent
  before recovery.
- **Recordings.** A type that takes them needs the hooks in ``RECORD_HOOKS`` too, and
  asks for them with ``check_record_hooks``. A family of ``DigitalScope`` itself has
  no capture, and doesn't.
- **Never clear.** A USBTMC clear sent while the MSO2024B was busy hung its USB link
  until a power cycle (bench), so the class never clears a scope, and
  refuses a family that would poll the status byte (READ_STB is a class control
  request too). Whatever a hook asks, the App bars the transport a scope unit's
  worker uses, so that neither request reaches the device
  (``bar_class_requests``); a family's own ``open_transport`` must return a
  UsbtmcTransport over the real node's port, or the unit fails closed. A scope has
  no outputs, so its quarantine ends by re-enumeration (a quarantine incident,
  ``beamfind.scope.incident``).
- **Services.** The App attaches the driver's ``DriverServices`` once as it starts
  (``attach``); until then ``services`` refuses, so nothing reaches the leases, the
  stimulus stamps or the background schedule without them. A scope whose attach
  failed takes no call but bench_safe's (``App.unattached``).
- **Rules.** ``check_class`` holds the class's rules, beside ``ScopeDriver``'s.
  ``DigitalScope`` is an
  equipment class, so ``check_driver`` runs them after a family's own.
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
  driver for the sequence's length (``arm_permit``), for the ``begin_write`` of a type
  that can leave the scope waiting (Task 22); ``command_set`` never passes through it,
  so it never has one.
- **The class's own methods** (``attach``, the polls, ``before_write``, the sequence
  wrapper and the tools) are the class's policy. A type may change them, as
  ``CountingScope`` does, and a family doesn't.
"""

import dataclasses
import itertools
import math
from abc import abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from fractions import Fraction
from types import MappingProxyType
from typing import Annotated, ClassVar, Literal, get_args

import anyio
from pydantic import Field, PrivateAttr, field_serializer

from beamfind.effects import Effect
from beamfind.instruments.base import (
    CallContext,
    ModelRow,
    ToolError,
    ToolInput,
    ToolResult,
    check_hooks,
    check_kept,
    equipment_class,
    equipment_type,
    inherits,
    tool,
)
from beamfind.numbers import Sentinel
from beamfind.scope.base import ArmPermit, ScopeDriver
from beamfind.scope.captures import CaptureStaging, CaptureStore
from beamfind.scope.configure import ConfigureOut
from beamfind.scope.setups import SETUP_SEQUENCE_S
from beamfind.scope.types import (
    IN_UNIT,
    TRIGGER_STATES,
    AcquisitionChange,
    AcquisitionSettings,
    Channel,
    ChannelChange,
    ChannelSettings,
    DigitalSettings,
    HeldTrigger,
    Line,
    LineSettings,
    LogicChange,
    LogicSettings,
    PlacedTimebase,
    PlainChannel,
    RawWaveform,
    SampleMeaning,
    ScreenImage,
    Source,
    TerminatedChannel,
    Timebase,
    TimebaseChange,
    TriggerChange,
    TriggerSettings,
    TriggerState,
    UnitChannel,
    UnitTrigger,
)
from beamfind.scope.watch import ArmView
from beamfind.scope.waveform import Waveform, signed_rails, validity
from beamfind.stores import StoreRefused
from beamfind.transports.base import ContractViolation
from beamfind.workers import (
    Health,
    SequenceContext,
)

PanelLock = Literal["locked", "unlocked", "unknown"]
StopAfter = Literal["sequence", "runstop"]
# Allow for a full set of channel readings on a four-channel model.
STATUS_SEQUENCE_S = 30.0


class Unsupported(Exception):
    """A digital hook, on a family with no digital lines, or one of ``RECORD_HOOKS``, on
    a family that Beamfind takes no recordings of."""


# Every scope family's paragraph of the server's instructions, which counts once
# however many families a bench has. What holds for each tool is in its description.
INSTRUCTIONS_PARAGRAPH = """\
Scopes:
- <instrument>_capture takes a new record, or reads the one on screen with \
record="on_screen". Read either with capture_info and capture_window.
- For a transient Beamfind causes, use <instrument>_arm, then the stimulus, \
then <instrument>_fetch, if the scope has them.
- Beamfind never clears a scope. If one stops answering, do what the refusal says.
"""

NO_RECORDINGS = "Beamfind takes no recordings of this scope"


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
    table can't, such as which time/div settings a model really takes. ``profile``
    is the name under which the catalog cites the model's manual, which a model from
    its manual needs (``ModelRow.from_manual``)."""

    analog_channels: int
    bandwidth_hz: float
    record_lengths: tuple[int, ...]
    digital_channels: int = 0
    seconds_per_div: tuple[float, float]
    profile: Annotated[str | None, Field(exclude_if=lambda name: name is None)] = None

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

    def channel_names(self) -> tuple[str, ...]:
        return tuple(f"CH{n}" for n in range(1, self.analog_channels + 1))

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
    "probe_convention": ("gain", "attenuation"),
    "trigger_place": ("delay", "percent"),
}


@dataclass(frozen=True)
class ScopeCapabilities:
    """What a scope family can and can't do: data, never a brand.

    - ``header_mode``: how replies' headers are turned off (``"off_command"``, the
      Tek's ``HEADer OFF``), or ``"none"`` for a family whose replies carry none.
    - ``probe_convention``: whether the scope gives a probe's gain (output over
      input: a 10× probe is 0.1) or its attenuation (10).
    - ``sentinels``: the family's sentinel values and what each means, for
      ``parse_nr3``.
    - ``offset_ranges``: (largest V/div, offset limit in V) pairs at the probe tip
      with a 1× probe, ascending by V/div; the last may be unbounded (``math.inf``).
      Empty for a scope whose channels have no offset.
    - ``average_counts``: the average counts the family takes, ascending.
    - ``bw_limits``: the family's bandwidth limit words, such as ``"20mhz"`` and
      ``"full"``.
    - ``record_divisions``: how many horizontal divisions a record covers. Every wait
      for a recording goes by it.
    - ``trigger_place``: how a program says where the trigger lies in the record: with
      the ``"delay"`` from it to the record's centre in seconds, or as a ``"percent"`` of
      the record.
    - ``holdoff_s``: the least and the most holdoff in seconds.
    - ``setup_s``, ``turn_on_s`` and ``run_s``: how much longer than an MSO2000 the scope can
      take to give its setup, to answer after a channel is turned on, and to give its first
      answer after RUN. A capture's and an arm's time limits allow for them.
    - ``scale_moves_level``: whether a channel's new scale moves the trigger level.
    - ``probe_ratios``: the only probe ratios that the scope takes, ascending. Empty for one
      that takes any.
    - ``has_50_ohms``: whether a channel's input can be switched to 50 ohms.
    - ``position_div``: how many divisions a trace can be moved, up or down.
    """

    header_mode: Literal["off_command", "none"]
    probe_convention: Literal["gain", "attenuation"]
    sentinels: Mapping[float, str]
    offset_ranges: tuple[tuple[float, float], ...]
    average_counts: tuple[int, ...]
    bw_limits: tuple[str, ...]
    record_divisions: int
    trigger_place: Literal["delay", "percent"] = "delay"
    holdoff_s: tuple[float, float] = (20e-9, 8.0)
    setup_s: float = 0.0
    turn_on_s: float = 0.0
    run_s: float = 0.0
    scale_moves_level: bool = False
    probe_ratios: tuple[int, ...] = ()
    has_50_ohms: bool = False
    position_div: int = 4

    def __post_init__(self) -> None:
        for name, choices in _CHOICES.items():
            if getattr(self, name) not in choices:
                raise ValueError(
                    f"{name} must be one of {', '.join(map(repr, choices))}, not"
                    f" {getattr(self, name)!r}"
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
        if not (_whole(self.record_divisions) and self.record_divisions >= 1):
            raise ValueError(
                "record_divisions must be a whole number of at least 1, not"
                f" {self.record_divisions!r}"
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
                "offset_ranges must be a tuple of (largest V/div, offset"
                " limit in V) pairs, both above 0, the limit finite, ascending by"
                f" V/div, not {ranges!r}"
            )


# The class's own methods: its policy, which a family doesn't override.
_CLASS_LAYER = (
    "_poll_read",
    "poll_running",
    "poll_trigger_state",
    "snapshot",
    "_keep_view",
    "_status_call",
    "_arm_view",
    "_saved_setup",
    "status",
    "_configure",
    "screenshot",
    "_channels_check",
    "keep_channel",
    "_prune",
)


@dataclass(frozen=True)
class TimedScreenImage(ScreenImage):
    """A screen image with the state and time read just before its request."""

    running: bool
    trigger_state: TriggerState
    taken_wall: float


@equipment_class
class DigitalScope(ScopeDriver):
    """The scope equipment class. See the module docstring."""

    capabilities: ClassVar[ScopeCapabilities]
    # How much longer than others its pictures and recordings may take, over a slow link.
    slow_link_s: ClassVar[float] = 0.0
    # Whether a model's row has every channel, so that a request can be checked by it before
    # the scope is asked.
    channels_known: bool = True
    # Whether the acquisition mode decides which record lengths the scope can have.
    mode_limits_length: ClassVar[bool] = False
    models: ClassVar[tuple[ScopeModelRow, ...]]
    # Whether the probe ratio is a voltage probe's alone, so that amps don't go by it.
    ratio_for_volts_alone: ClassVar[bool] = False
    # Whether Beamfind sets a channel's unit and Invert, and reads its numbers in amps.
    sets_unit: ClassVar[bool] = False
    instructions_paragraph = INSTRUCTIONS_PARAGRAPH

    @classmethod
    def check_class(cls) -> None:
        """The class's rules for a family, beside ``ScopeDriver``'s: capabilities given;
        scope rows; each hook as the class declares it; and the class's own methods left
        alone."""
        name = cls.__qualname__
        capabilities = getattr(cls, "capabilities", None)
        if not isinstance(capabilities, ScopeCapabilities):
            raise TypeError(
                f"{name}.capabilities must be a ScopeCapabilities, not {capabilities!r}"
            )
        rows = [row for row in cls.models if not isinstance(row, ScopeModelRow)]
        if rows:
            raise TypeError(
                f"{name}.models must hold ScopeModelRow rows, not {rows[0]!r}"
            )
        check_kept(
            cls,
            equipment_type(cls),
            _CLASS_LAYER,
            "the scope class's own policy, which a family doesn't change",
        )
        check_hooks(cls, DigitalScope, _SCOPE_HOOKS)

    # The class's own methods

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

    # Sequences

    def _header_off(self, ctx: SequenceContext) -> None:
        if self.capabilities.header_mode == "off_command":
            with ctx.framing():
                ctx.send("header", {"state": "OFF"})

    # Session

    @abstractmethod
    def read_errors(self, ctx: SequenceContext) -> list[str]:
        """The scope's errors since the last read, each as ``"<code> <text>"``,
        clearing them."""

    @abstractmethod
    def panel_lock_state(self, ctx: SequenceContext) -> PanelLock:
        """Whether the front panel is locked; ``"unknown"`` where it can't be read
        or the reply is in none of the known forms."""

    @abstractmethod
    def panel_release(self, ctx: SequenceContext) -> None:
        """Release a locked front panel (the class never locks one)."""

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

    def channel_unit(self, ctx: SequenceContext, ch: str) -> str | None:
        """What ``ch``'s numbers are in. None: not read."""
        return "V"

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
        """Set a line or its shared threshold, then read the settings back."""
        raise Unsupported("This scope has no digital lines")

    def digital_lines(self, ctx: SequenceContext) -> list[Line]:
        """The identified model's digital lines, in order: none on a DPO."""
        identity = ctx.unit.identity
        assert identity is not None and isinstance(identity.row, ScopeModelRow)
        row = identity.row
        return [n for n in get_args(Line) if row.source_number(n) is not None]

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

    # Waveform

    # These are ``RECORD_HOOKS``.

    def channel_on(self, ctx: SequenceContext, ch: str) -> bool:
        """Whether ``ch`` is on (displayed): the precondition for every query about
        its record. A reply it can't read raises a ToolError, never False: unknown
        is never reported as off."""
        raise Unsupported(NO_RECORDINGS)

    def waveform_read(
        self, ctx: SequenceContext, ch: str, *, width: Literal[1, 2]
    ) -> RawWaveform:
        """Transfer ``ch``'s whole record, ``width`` bytes a sample, checking the
        family's preconditions first: the one transfer path."""
        raise Unsupported(NO_RECORDINGS)

    def to_waveform(self, raw: RawWaveform) -> Waveform:
        """Turn a transferred record into the calibrated waveform. No I/O."""
        raise Unsupported(NO_RECORDINGS)

    def sample_meaning(self, raw: RawWaveform) -> SampleMeaning:
        """Which of a transferred record's codes are clipped, its values' unit and
        whether the scope inverted it. No I/O: ``waveform_read`` keeps what this
        needs in ``raw.preamble``."""
        raise Unsupported(NO_RECORDINGS)

    # Screen

    @abstractmethod
    def screen_image(self, ctx: SequenceContext) -> TimedScreenImage:
        """The screen as a PNG, putting back what it changed."""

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
        state = self.trigger_state(ctx)
        # A Single can finish between queries. Both views use the same readings.
        snap = self._compact(channels, acquisition.running, state)
        self._keep_view(ctx, snap)
        notices = list(ctx.unit.notices)
        frozen = ctx.frozen_notice
        if frozen is not None:
            notices.append(frozen)
        result = ScopeStatus(
            pending_arm=self._arm_view(ctx),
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

    def _keep_view(self, ctx: SequenceContext, view: dict) -> None:
        """Store what bench_status shows of the scope."""
        ctx.unit.snapshot, ctx.unit.snapshot_at = view, view["observed_at"]

    def _status_call(self, ctx: SequenceContext) -> ScopeStatus:
        """What the status tool runs, and no other."""
        return self._status(ctx)

    def _arm_view(self, ctx: SequenceContext) -> ArmView | None:
        """The recording that waits for its trigger, on a type that can arm one."""
        return None

    async def _saved_setup(self, call: CallContext, notices: list[str]) -> str | None:
        """The setup saved before the live lease's first change, on a type that saves
        one. It's read off the worker, and what can't be read goes to ``notices``."""
        return None

    @tool(name="status", title="Scope status", effect=Effect.PASSIVE)
    async def status(self, call: CallContext, args: StatusArgs) -> ScopeStatus:
        """Check the scope's settings and status without changing them.
        Read the channels, digital lines where fitted, timebase, trigger and
        acquisition. The trigger fields source, slope and level_v are omitted
        unless the trigger type reads as edge. A null reading is unavailable or
        inapplicable. An unread trigger state is "unknown". See notices for
        what the trigger reply can establish. Includes fixed outputs and the
        last capture ID."""
        result = await self.sequence_call(
            call,
            self._status_call,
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
        result.saved_setup_id = await self._saved_setup(call, result.notices)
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

    async def _configure(
        self,
        call: CallContext,
        check: Callable[[ScopeModelRow | None], None],
        change: Callable[[SequenceContext], ConfigureOut],
        *,
        empty: bool,
        arm_permit: ArmPermit | None = None,
    ) -> ConfigureOut:
        """The frame of a type's configure tool, whose arguments are its own: ``check``
        the request against the model's row (None: not identified yet), then make the
        ``change`` in one write sequence. An ``empty`` request sends nothing."""
        worker = call.app.workers[self.unit.name]
        identity = worker.state.identity
        known = self.channels_known
        check(identity.row if identity and known else None)
        if empty:
            return ConfigureOut()

        def make(ctx: SequenceContext) -> ConfigureOut:
            with ctx.report_writes_on_error():
                result = change(ctx)
            result._generation = ctx.unit.generation
            return result

        def check_model(ctx: SequenceContext) -> None:
            # Identification may have changed while the request waited.
            current = ctx.unit.identity
            if current is None:
                raise ToolError(
                    f"{self.unit.name} hasn't been identified", unit=self.unit.name
                )
            if current is not identity or not known:
                check(current.row)

        result = await self.sequence_call(
            call,
            make,
            label="configure",
            deadline_s=SETUP_SEQUENCE_S + STATUS_SEQUENCE_S,
            writes=True,
            arm_permit=arm_permit,
            before_framing=check_model,
        )
        # A recovery during error collection can change what is now running.
        if not worker.state.connected or worker.state.generation != result._generation:
            result.notes.append(
                "These settings were read before the connection changed. Check"
                f" {self.unit.name}_status for the current settings."
            )
        return result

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

    def keep_channel(
        self, stage: CaptureStaging, raw: RawWaveform, wf: Waveform, settings: dict
    ) -> Waveform:
        """Stage a transferred channel with its ``settings``, to which this adds what
        the family says of its samples, and return its waveform with them. A unit
        other than volts and a reading of the inversion are kept with the settings. A
        channel that ``capture_info`` would read back with other numbers isn't kept."""
        meaning = self.sample_meaning(raw)
        settings["rails"] = list(meaning.clipped)
        settings["sentinel_codes"] = sorted(wf.provenance.get("sentinel_codes", ()))
        # Over what the channel is set to now: these are the record's.
        if settings.get("unit", meaning.unit) != meaning.unit:
            settings |= dict.fromkeys(settings.keys() & IN_UNIT)
        if meaning.unit != "V" or "unit" in settings:
            settings["unit"] = meaning.unit
        if meaning.inverted is not None or "inverted" in settings:
            settings["inverted"] = meaning.inverted
        if not _reads_back(raw, wf, settings):
            raise ToolError(
                f"{raw.channel} wouldn't read back with the numbers it has now, so it"
                " isn't kept. That's a mistake in Beamfind's driver for this scope",
                unit=self.unit.name,
            )
        stage.add_channel(
            raw.channel,
            raw.codes,
            dtype="int8" if raw.width == 1 else ">i2",
            preamble=raw.preamble,
            points=wf.codes.size,
            filter_hz=raw.filter_hz,
            settings=settings,
        )
        kept = {"rails": settings["rails"], "settings": settings}
        return dataclasses.replace(wf, provenance=wf.provenance | kept)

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
            deadline_s=SETUP_SEQUENCE_S + self.slow_link_s,
            writes=True,
            arm_permit="screenshot",
        )


def _reads_back(raw: RawWaveform, wf: Waveform, settings: dict) -> bool:
    """Whether what is kept of a channel gives the numbers of ``wf``, read as
    ``capture_info`` does. A scope that sends unsigned bytes needs 128 taken off its
    samples, their offset and both clipping codes, and one left out shows nowhere else."""
    import numpy as np

    from beamfind.instruments._tek_scope import calibration

    codes = np.frombuffer(raw.codes, dtype=f">i{raw.width}")
    low, high = settings["rails"]
    lowest, highest = signed_rails(raw.width)
    if not (lowest <= low < high <= highest and np.array_equal(codes, wf.codes)):
        return False
    try:
        numbers = calibration(raw.preamble)
    except ValueError:
        return False
    names = ("XZERO", "XINCR", "YMULT", "YOFF", "YZERO")
    scaling = [wf.t0, wf.dt, wf.y_mult, wf.y_off, wf.y_zero]
    inside = (codes > low) & (codes < high)
    kept = validity(codes, rails=(low, high), sentinel_codes=settings["sentinel_codes"])
    return [numbers[name] for name in names] == scaling and np.array_equal(
        kept, wf.valid & inside
    )


# What a type that takes recordings needs of a family beside the abstract hooks.
RECORD_HOOKS = ("channel_on", "waveform_read", "to_waveform", "sample_meaning")


def check_record_hooks(cls: type[DigitalScope]) -> None:
    """Refuse a family that leaves one of ``RECORD_HOOKS`` out, for its type's
    ``check_class``."""
    if missing := [hook for hook in RECORD_HOOKS if inherits(cls, DigitalScope, hook)]:
        raise TypeError(f"{cls.__qualname__} must implement {', '.join(missing)}")


# The hooks a family gives or may override, each declared in the class.
_SCOPE_HOOKS = frozenset(
    {
        *DigitalScope.__abstractmethods__,
        *RECORD_HOOKS,
        "channel_unit",
        "level_channel",
        "require_probe_ratio",
        "scale_for_offset",
    }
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
    channels: dict[
        str, ChannelSettings | UnitChannel | TerminatedChannel | PlainChannel
    ]
    digital: DigitalSettings | None = Field(
        None, exclude_if=lambda value: value is None
    )
    timebase: Timebase | PlacedTimebase
    trigger: TriggerSettings | UnitTrigger | HeldTrigger | LogicSettings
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
