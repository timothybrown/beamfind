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
  flag that says a hook is there needs the family's own (the setup hooks and
  ``screen_image`` stay staged for their tasks).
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
- **The class's own methods** (``attach``, ``supports``, the polls and
  ``before_first_write``) are the class's policy: a family doesn't override them.
"""

import inspect
import itertools
import math
import time
from abc import ABCMeta, abstractmethod
from annotationlib import Format
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import FunctionType, MappingProxyType
from typing import ClassVar, Literal

from beamfind.config import UnitConfig
from beamfind.instruments.base import (
    Driver,
    DriverServices,
    ModelRow,
    equipment_class,
)
from beamfind.numbers import Sentinel
from beamfind.scope.types import (
    TRIGGER_STATES,
    AcquisitionChange,
    AcquisitionSettings,
    ChannelChange,
    ChannelSettings,
    LearnCheck,
    RawWaveform,
    ScreenImage,
    Timebase,
    TimebaseChange,
    TriggerChange,
    TriggerSettings,
    TriggerState,
)
from beamfind.scope.waveform import Waveform
from beamfind.transports.usbtmc import StbMode
from beamfind.workers import SequenceContext

PanelLock = Literal["locked", "unlocked", "unknown"]
StopAfter = Literal["sequence", "runstop"]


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
# it isn't plain. (The setup hooks and screen_image stay staged: a family may set
# their flags before its later tasks implement them.)
_NEEDED: dict[str, str] = {
    "read_errors": "",
    "panel_release": "",
    "acquisition_counter": "",
    "record_triggered": (
        ", and a stop at the panel shows the same trigger status as a finished Single"
    ),
}
# Each hook, with the parameters after self its signature must take: positional,
# then keyword.
_SCOPE_HOOKS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "read_errors": (("ctx",), ()),
    "panel_lock_state": (("ctx",), ()),
    "panel_release": (("ctx",), ()),
    "channel_get": (("ctx", "ch"), ()),
    "channel_set": (("ctx", "ch", "change"), ()),
    "probe_ratio_settable": (("ctx", "ch"), ()),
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
    "before_first_write": (("ctx",), ()),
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
    "poll_running",
    "poll_trigger_state",
    "poll_acquisition_counter",
    "before_first_write",
)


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
                " a scope's calls are refused, when they must be, only on a unit"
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
        """Keep the App's services (``Driver.attach``), once."""
        if not isinstance(services, DriverServices):
            raise TypeError(f"attach takes DriverServices, not {services!r}")
        if self._services is not None:
            raise RuntimeError(
                f"{self.unit.name}'s driver has its services already: they are"
                " attached once"
            )
        self._services = services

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

    def poll_running(self, ctx: SequenceContext) -> bool:
        """``running`` for a wait loop: a reply in none of the known forms is
        ambiguous I/O there (``ctx.poison``), so nothing more is sent before
        recovery."""
        value = self.running(ctx)
        if value is not True and value is not False:
            ctx.poison(
                f"{self.unit.name}'s run state read as none of its known forms while"
                " waiting"
            )
        return value

    def poll_trigger_state(self, ctx: SequenceContext) -> TriggerState:
        """``trigger_state`` for a wait loop: ``"unknown"`` (a reply in none of the
        known forms) is ambiguous I/O there, as in ``poll_running``."""
        state = self.trigger_state(ctx)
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
        value = self.acquisition_counter(ctx)
        if not (_whole(value) and value >= 0):
            ctx.poison(
                f"{self.unit.name}'s acquisition count read as none of its known"
                " forms while waiting"
            )
        return value

    def before_first_write(self, ctx: SequenceContext) -> None:
        """Does nothing yet, and nothing calls it yet. It is where the save of the
        setup before a lease's first change will go (Design 8): the class will
        call it before each writing hook, and a family's hook that writes inside a
        read will call it first."""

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

    @abstractmethod
    def probe_ratio_settable(self, ctx: SequenceContext, ch: str) -> bool:
        """Whether ``ch``'s probe ratio may be set: False where the probe sets its
        own."""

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
        self, ctx: SequenceContext, change: TriggerChange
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

    def screen_image(self, ctx: SequenceContext) -> ScreenImage:
        """The screen as a PNG, putting back what it changed. Optional: flag
        ``supports_screenshots``."""
        raise Unsupported(self._absent("screen_image"))

    # Outputs

    @abstractmethod
    def outputs_inventory(self) -> list[str]:
        """The scope's own outputs, each described, such as a probe compensation
        terminal that is always on. No I/O."""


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
