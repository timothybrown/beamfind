"""The driver base class, the tool decorator and what tools return (Design 6, 7, 9.1
and 13).

A driver is one ``Driver`` subclass per instrument family. It declares its model,
the table of instrument models it serves (``models``: one ``ModelRow`` each) and its
catalog as class attributes, implements the hooks the worker and the tools call, and
declares its tools with ``@tool``.

- **Hooks** run on the worker's thread with a ``SequenceContext`` and return plain
  values, never coroutines; ``check_parsed`` (before a direct command is queued) and
  ``check_wire`` take no context and do no I/O. The base versions fail closed:
  ``recover`` quarantines with no I/O, ``live_predicates`` establishes nothing
  (which refuses), ``check_limits`` refuses any argument that bears on safety, and
  an output-bearing driver must implement its own turning off, snapshot, idle hook,
  error collection and write framing. ``check_parsed``, ``check_wire`` and
  ``before_query`` refuse nothing in the base: they are where a family refuses what
  its catalog lists but a unit's model lacks, such as a channel.
- **Tools** are ``async def`` methods declared with ``@tool``. The declaration is the
  only place a tool's effect class comes from: its read-only hint, its mark (the
  user approves each call in Claude Code's prompt) and the units it writes all follow
  from the effect. ``tool_specs`` binds the declared function itself, so an override
  that isn't declared, or a wrapper put around a declaration, fails the class's check
  instead of running under another method's effect.
- **Inputs refuse unknown keys.** A tool's input model, and every model in it,
  subclasses ``ToolInput`` (``extra="forbid"``), so the arguments the user approves
  in Claude Code's prompt are the ones the server acts on (Design 9.2).
- **Write sequences** are framed by ``write_sequence``: ``begin_write``, the body,
  then ``end_write`` inside ``ctx.cleanup()`` (ruling R27), however the body ends.
- **Checks.** ``check_driver`` checks a driver class whole: its attributes, its hooks
  and its tools, with the tools' models resolved, and each layer's own rules
  (``check_class``: a family's, then those of its equipment class, such as the
  scope's; each only checks, and one that changes a class is refused).
  The loader runs it on every driver before any is used, and every driver's
  construction runs it again.
- **Services.** ``attach`` hands a driver what the App lends it beyond its
  sequences (``DriverServices``), once, as the App starts.
"""

import base64
import dataclasses
import inspect
import math
import re
import time
import typing
from annotationlib import Format
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from types import FunctionType
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from mcp_types import ImageContent
from pydantic import BaseModel, ConfigDict, PrivateAttr

from beamfind.arming import LevelRange
from beamfind.catalog.model import Form
from beamfind.catalog.scpi import ParsedCommand
from beamfind.config import (
    OPTIONAL_FIELDS,
    RESERVED_UNIT_NAMES,
    SERIAL_FIELDS,
    UNIT_NAME,
    ChannelLimit,
    ConfigError,
    UnitConfig,
)
from beamfind.effects import MARKED_EFFECTS, Effect
from beamfind.limits import ChannelPolicy, LimitsError, LimitsModel
from beamfind.sim.kernel import SimDevice
from beamfind.sim.serial_port import SimLineDevice
from beamfind.transports.base import AmbiguousIO, Transport
from beamfind.transports.discovery import open_usbtmc
from beamfind.transports.serial import LineFraming, LineSettings
from beamfind.transports.usbtmc import StbMode
from beamfind.workers import (
    IDN_ENTRY,
    UNTESTED,
    Authority,
    Health,
    SequenceContext,
    UnitState,
)

if TYPE_CHECKING:
    from beamfind.app import App, SessionInfo
    from beamfind.service_timer import TimerHooks

# The repository's, or a release's, catalogs/ folder (Design 14), found from this
# file's own location, never from the working directory. Releases are installed
# editable from their own directory (Task 27), so this is the release's own.
CATALOG_DIR = Path(__file__).resolve().parents[3] / "catalogs"

# The most characters of JSON a result's one-line summary carries.
SUMMARY_MAX = 2000

# Builder's numbers. A tool's own name, as declared, is lower-case words joined by
# single underscores, at most MAX_TOOL_PART characters. Its full name is its prefix
# (the unit's name, at most 16 characters, or bench, capture, command or job), "_",
# and its own name: at most MAX_TOOL_NAME, so that Claude Code's name for it,
# "mcp__beamfind__<name>", stays within 64 characters.
TOOL_PART = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*")
MAX_TOOL_PART = 32
TOOL_NAME = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)+")
MAX_TOOL_NAME = 49
# A driver's model: what a unit's ``driver`` names in the bench file.
MODEL_NAME = re.compile(r"[a-z][a-z0-9_]{0,31}")
# A key of a unit's wiring table that a driver declares (``wiring_keys``).
WIRING_KEY = re.compile(r"[a-z][a-z0-9_]*")
USB_ID = re.compile(r"[0-9a-fA-F]{4}")
CATALOG_FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\.json")

# What an identity refusal gives as the next step. (The base identify reads
# IDN_ENTRY, IEEE 488.2's *IDN?, in every catalog.)
IDENTITY_NEXT_STEP = (
    "check that the bench file's serials and driver name the instrument on this USB"
    " port; a model the driver doesn't list is refused"
)

# Where @tool records its declaration on the function.
_MARK = "__beamfind_tool__"
_POSITIONAL = (
    inspect.Parameter.POSITIONAL_ONLY,
    inspect.Parameter.POSITIONAL_OR_KEYWORD,
)


class ToolError(Exception):
    """A tool's failure as the user is told it (Design 13): what happened and, where
    known, the unit, the command, what was tried, the instrument's errors and the
    next step. ``str()`` puts each part on its own line, leaving out those not given.
    """

    def __init__(
        self,
        what: str,
        *,
        unit: str | None = None,
        command: str | None = None,
        tried: str | None = None,
        errors: Iterable[str] = (),
        next_step: str | None = None,
    ) -> None:
        if isinstance(errors, str):
            raise TypeError("errors is a list of error texts, not one string")
        super().__init__(what)
        self.what = what
        self.unit = unit
        self.command = command
        self.tried = tried
        self.errors: list[str] = list(errors)
        self.next_step = next_step

    def lines(self, *, instrument: str = "instrument") -> list[str]:
        lines = [self.what]
        for label, value in (
            (instrument, self.unit),
            ("command", self.command),
            ("tried", self.tried),
        ):
            if value is not None:
                lines.append(f"{label}: {value}")
        if self.errors:
            lines.append("instrument errors:")
            lines.extend(f"  {error}" for error in self.errors)
        if self.next_step is not None:
            lines.append(f"next step: {self.next_step}")
        return lines

    def __str__(self) -> str:
        return "\n".join(self.lines())


class ToolInput(BaseModel):
    """A tool's input: every tool's input model, and every model nested in one,
    subclasses it. It refuses unknown keys, so an argument the user approves in
    Claude Code's prompt is never one the server ignores (Design 9.2)."""

    model_config = ConfigDict(extra="forbid")


class ToolResult(BaseModel):
    """What a tool returns: every tool's output model subclasses it. The worker adds
    its notes, such as the instrument's errors, to ``notes``.

    A tool may attach images (``attach_image``), which the server sends after the
    summary as MCP image content (``extra_content``). They're kept in a private
    attribute, so they never reach the structured result, the summary or the output
    schema the tool list gives."""

    notes: list[str] = []
    _images: tuple[ImageContent, ...] = PrivateAttr(default=())

    def attach_image(self, data: bytes, mime_type: Literal["image/png"]) -> None:
        """Attach an image, given as its bytes, after any attached before. Raises
        TypeError if ``data`` isn't bytes and ValueError for any type but PNG."""
        if not isinstance(data, bytes):
            raise TypeError(f"an image is its bytes, not {type(data).__name__}")
        if mime_type != "image/png":
            raise ValueError(f"an image must be image/png, not {mime_type!r}")
        image = ImageContent(
            data=base64.b64encode(data).decode("ascii"), mime_type=mime_type
        )
        # A new tuple, not an append: attaching to a copy leaves the original as is.
        self._images = (*self._images, image)

    def extra_content(self) -> list[ImageContent]:
        """The content sent after the summary: the attached images, in order."""
        return list(self._images)

    def summary(self) -> str:
        """The one-line text sent beside the structured result: by default its JSON,
        cut at SUMMARY_MAX characters, the last of them an ellipsis."""
        text = self.model_dump_json()
        if len(text) <= SUMMARY_MAX:
            return text
        return text[: SUMMARY_MAX - 1] + "…"


OutputState = Literal["off", "on", "unknown"]


class SafeReport(ToolResult):
    """Results of a stop request on an instrument's switchable outputs.
    Each reads off, on or unknown. Check ``details`` for readings and
    ``cannot_switch`` for fixed outputs such as Trigger Out."""

    unit: str
    outputs: dict[str, OutputState]
    details: dict[str, str] = {}
    cannot_switch: list[str] = []
    errors: list[str] = []


@dataclass(frozen=True)
class ModelRow:
    """One instrument model a driver serves, as ``*IDN?`` names it.

    ``idn_maker`` and ``idn_model`` are ``*IDN?``'s first two fields (the maker is
    compared case-insensitively); ``pid`` is its USB product ID, or None for an
    instrument reached through a USB-serial cable, whose USB ID is the cable's;
    ``name_seen`` says the name was seen on a real unit, not inferred from the
    manual; ``bench_checked`` holds the firmware versions, as ``parse_firmware``
    gives them, the driver was checked with on a bench (empty for none). A family
    subclasses it for its own data, such as a supply's channels."""

    idn_maker: str
    idn_model: str
    pid: str | None
    name_seen: bool
    bench_checked: frozenset[str]


@dataclass(frozen=True)
class Identity:
    """An identity ``check_identity`` accepted: the table's row for it, the serial
    and the firmware it read."""

    row: ModelRow
    serial: str
    firmware: str

    @property
    def bench_checked(self) -> bool:
        """Whether the driver was checked on a bench with this model and firmware."""
        return self.firmware in self.row.bench_checked


def status_identity(identity: Identity | None) -> tuple[str | None, str | None]:
    """The identified model and firmware for a status result."""
    if identity is None:
        return None, None
    return identity.row.idn_model, identity.firmware


def untested_notice(
    *,
    family: str,
    checked: str | None,
    identity: Identity,
    sentence: str,
    model_name: str | None = None,
    instrument: str = "instrument",
) -> str:
    """The notice for a unit whose model and firmware the driver wasn't checked with
    on a bench, one frame for every family: ``family`` is the family's label,
    ``checked`` what the driver was checked with (None for nothing yet), then the
    unit's model and firmware, the driver's own ``sentence``, and where to report.
    ``model_name`` is for a family whose ``*IDN?`` model field reads badly in the
    sentence (a bare "45"): it names the model in the notice in place of the row's
    ``idn_model``. None, the default, uses ``idn_model``."""
    so_far = (
        f"hasn't been checked on any {instrument} yet"
        if checked is None
        else f"has been checked only with {checked}"
    )
    model = identity.row.idn_model if model_name is None else model_name
    return (
        f"{UNTESTED} Beamfind's {family} driver {so_far}; this {instrument} is"
        f" model {model} on firmware {identity.firmware}. {sentence} If it"
        " works, or if you hit a bug, please say so at"
        " github.com/timothybrown/beamfind/issues."
    )


@dataclass(frozen=True)
class DriverServices:
    """What the App lends one driver beyond its unit's sequences (``Driver.attach``):
    the leases, the stimulus stamps, the wall clock, the state directory and its
    unit's worker's background schedule. A hook holds only its ``SequenceContext``,
    and a driver is built from its unit alone, so these reach a driver no other way.

    - ``wall()``: the App's wall clock, which dates leases and stimulus stamps.
    - ``state_dir``: the bench file's state directory.
    - ``holds_lease(unit, session)`` and ``lease_epoch(unit)``: the lease manager's.
      ``session`` is the session's raw token, as a hook's ``ctx.authority.session``
      carries it, never its hash: the lease manager hashes it.
    - ``taken_back(unit)``: whether the lease manager holds a takeover of the
      unit (the user took it back, or the lease file was set aside at start-up),
      waiting on its lock: a scope's own refusal of a write until
      ``bench_reclaim``.
    - ``setup_kept(unit)`` and ``mark_setup_kept(unit, epoch, setup_id)``: the lease
      manager's mark of the lease a unit's setup was last kept for, which lasts a
      restart with the leases (a scope's save before the first change).
    - ``stimulus_snapshot(session, unit, since_wall)``,
      ``last_write_elsewhere(session, unit, since_wall)`` and
      ``running_elsewhere(session, unit)``: the App's, with the same raw token.
      Note the order: the session comes first here, the unit first in
      ``holds_lease``.
    - ``schedule_background``, ``cancel_background`` and ``background_scheduled``:
      the unit's own worker's (``InstrumentWorker``).
    """

    wall: Callable[[], float]
    state_dir: Path
    holds_lease: Callable[[str, str], bool]
    lease_epoch: Callable[[str], int]
    taken_back: Callable[[str], bool]
    setup_kept: Callable[[str], int]
    mark_setup_kept: Callable[[str, int, str], None]
    stimulus_snapshot: Callable[
        [str, str, float],
        tuple[list[tuple[str, str]], tuple[str, float, str] | None],
    ]
    last_write_elsewhere: Callable[[str, str, float], tuple[str, float, str] | None]
    running_elsewhere: Callable[[str, str], list[tuple[str, str]]]
    schedule_background: Callable[..., None]
    cancel_background: Callable[[str], None]
    background_scheduled: Callable[[str], bool]

    def __post_init__(self) -> None:
        if not isinstance(self.state_dir, Path):
            raise TypeError(f"state_dir must be a Path, not {self.state_dir!r}")
        for field in dataclasses.fields(self):
            if field.name != "state_dir" and not callable(getattr(self, field.name)):
                raise TypeError(
                    f"{field.name} must be callable, not {getattr(self, field.name)!r}"
                )


@dataclass(frozen=True)
class CallContext:
    """One tool call: its session, the App, how it was approved, and its progress
    callback ``(progress, total, message)``, which does nothing when the client sent
    no progress token."""

    session: SessionInfo
    app: App
    authority: Authority
    report_progress: Callable[[float, float | None, str | None], Awaitable[None]]


@dataclass(frozen=True)
class ToolSpec:
    """A tool as the server registers it.

    Frozen: a tool's effect is static. ``read_only`` (``readOnlyHint``) is False
    for every tool that isn't PASSIVE, and True for a PASSIVE one unless it writes
    Beamfind's own store (``@tool``'s ``read_only=False``, such as
    scope_setup_snapshot): it changes nothing on the bench, so it still writes no
    unit and takes no lease. ``marked`` follows from the effect, so it can't
    disagree with it.
    ``armable`` says whether bench_armed_call may run it under an arming grant: only
    a unit's ENERGIZE tool may be, and one may opt out (a raise of its limits, which
    the user approves in Claude Code's prompt each time). It never changes the mark.
    ``targets`` gives the units a call writes, so the server can check their leases.
    ``on_invalid``, if set, runs when the server's argument validation refuses a call
    (the handler never runs), with the caller's session, and returns a sentence the
    error ends with: bench_arm's ends the session's earlier grant, since the user
    approved the call in Claude Code's prompt before the server saw it (ruling R41).
    """

    name: str
    title: str
    description: str
    input_model: type[BaseModel]
    output_model: type[ToolResult]
    effect: Effect
    read_only: bool
    always_load: bool
    handler: Callable[[CallContext, BaseModel], Awaitable[ToolResult]]
    unit: str | None
    targets: Callable[[BaseModel], list[str]]
    on_invalid: Callable[[SessionInfo], str] | None = None
    armable: bool = False

    def __post_init__(self) -> None:
        name = self.name
        if (
            not isinstance(name, str)
            or not TOOL_NAME.fullmatch(name)
            or len(name) > MAX_TOOL_NAME
        ):
            raise ValueError(
                f"the tool name {name!r} must be <prefix>_<tool>: lower-case words"
                f" joined by single underscores, at most {MAX_TOOL_NAME} characters"
            )
        if self.unit is not None:
            if not isinstance(self.unit, str):
                raise TypeError(
                    f"{name}: expected an instrument name, got {self.unit!r}"
                )
            if not UNIT_NAME.fullmatch(self.unit) or self.unit in RESERVED_UNIT_NAMES:
                raise ValueError(f"{name}: {self.unit!r} isn't an instrument name")
            if not name.startswith(f"{self.unit}_"):
                raise ValueError(
                    f"the tool name {name!r} doesn't start with its instrument's {self.unit}_"
                )
        for field in ("title", "description"):
            value = getattr(self, field)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name}: {field} must be text, not {value!r}")
        if not _is_subclass(self.input_model, BaseModel):
            raise TypeError(
                f"{name}: input_model must be a pydantic BaseModel, not"
                f" {self.input_model!r}"
            )
        if not _is_subclass(self.output_model, ToolResult):
            raise TypeError(
                f"{name}: output_model must be a ToolResult, not {self.output_model!r}"
            )
        if not isinstance(self.effect, Effect):
            raise TypeError(f"{name}: effect must be an Effect, not {self.effect!r}")
        if self.effect is Effect.FORBIDDEN:
            raise ValueError(f"{name}: a FORBIDDEN tool is never offered")
        if type(self.read_only) is not bool:
            raise TypeError(
                f"{name}: read_only must be True or False, not {self.read_only!r}"
            )
        if self.read_only and self.effect is not Effect.PASSIVE:
            raise ValueError(
                f"{name}: read_only must be False, since its effect is"
                f" {self.effect.name}: only PASSIVE tools are read-only"
            )
        if type(self.always_load) is not bool:
            raise TypeError(
                f"{name}: always_load must be True or False, not {self.always_load!r}"
            )
        if type(self.armable) is not bool:
            raise TypeError(
                f"{name}: armable must be True or False, not {self.armable!r}"
            )
        if self.armable and (self.effect is not Effect.ENERGIZE or self.unit is None):
            raise ValueError(
                f"{name}: only an instrument's ENERGIZE tool is armable, not a"
                f" {self.effect.name} tool{'' if self.unit else ' with no instrument'}"
            )
        if not callable(self.handler) or not callable(self.targets):
            raise TypeError(f"{name}: handler and targets must be callable")
        if self.on_invalid is not None and not callable(self.on_invalid):
            raise TypeError(f"{name}: on_invalid must be callable or None")

    @property
    def marked(self) -> bool:
        """Whether the user approves each call in Claude Code's prompt,
        ``_meta["anthropic/requiresUserInteraction"]`` (Design 9.2): ENERGIZE and
        DESTRUCTIVE tools."""
        return self.effect in MARKED_EFFECTS


@dataclass(frozen=True)
class _Declaration:
    """What ``@tool`` recorded on ``fn``, the function it declared."""

    name: str
    title: str
    description: str
    effect: Effect
    always_load: bool
    fn: FunctionType
    read_only: bool | None = None
    # None: armable if it energizes (``tool_specs``); False: an ENERGIZE tool that
    # opts out. Nothing else passes ``check_driver``.
    armable: bool | None = None
    on_invalid: Callable[[Driver, SessionInfo], str] | None = None


@dataclass(frozen=True)
class _Tool:
    """A declared tool with its models resolved."""

    declaration: _Declaration
    input_model: type[BaseModel]
    output_model: type[ToolResult]


def tool[F: Callable[..., Awaitable[Any]]](
    *,
    name: str,
    title: str,
    effect: Effect,
    always_load: bool = False,
    read_only: bool | None = None,
    armable: bool | None = None,
    on_invalid: Callable[[Driver, SessionInfo], str] | None = None,
) -> Callable[[F], F]:
    """Declare a driver method as a tool:
    ``async def x(self, call: CallContext, args: In) -> Out``.

    ``name`` is the tool's own name; the unit's name and "_" go before it. The
    description is the method's docstring. ``In`` (a pydantic model) and ``Out`` (a
    ToolResult) are resolved with ``typing.get_type_hints`` when the driver is
    checked, so postponed annotations work. ``effect`` is the tool's effect class, for
    good: it is the only place the tool's effect comes from.

    ``read_only`` is left out (None) for every tool but one kind: a PASSIVE tool
    that writes Beamfind's own store, such as scope_setup_snapshot, gives False, so
    its ``readOnlyHint`` is false. It changes nothing on the bench, so it is still
    PASSIVE: unmarked, writing no unit and taking no lease. Anything else given is
    refused (a tool that isn't PASSIVE is never read-only, and the effect already
    says so).

    ``armable`` is whether bench_armed_call may run it under an arming grant. Left
    None, an ENERGIZE tool is armable and no other is; the one override is
    ``armable=False`` on an ENERGIZE tool (one that raises limits: the user approves
    each call in Claude Code's prompt). ``check_driver`` refuses any other.

    ``on_invalid`` adds guidance to an argument refusal, as for ``ToolSpec``. It
    is called with the unit's driver and the caller's session, so its sentence
    can use the unit's own settings.
    """
    if (
        not isinstance(name, str)
        or not TOOL_PART.fullmatch(name)
        or len(name) > MAX_TOOL_PART
    ):
        raise ValueError(
            f"the tool name {name!r} must be lower-case words joined by single"
            f" underscores, at most {MAX_TOOL_PART} characters"
        )
    if not isinstance(title, str) or not title.strip():
        raise ValueError(f"tool {name}: the title must be text, not {title!r}")
    if not isinstance(effect, Effect):
        raise TypeError(f"tool {name}: effect must be an Effect, not {effect!r}")
    if effect is Effect.FORBIDDEN:
        raise ValueError(f"tool {name}: a FORBIDDEN tool is never offered")
    if type(always_load) is not bool:
        raise TypeError(
            f"tool {name}: always_load must be True or False, not {always_load!r}"
        )
    if read_only is not None and (
        read_only is not False or effect is not Effect.PASSIVE
    ):
        raise ValueError(
            f"tool {name}: read_only may only be False, and only on a PASSIVE tool"
            f" that writes Beamfind's own store, not {read_only!r} on a"
            f" {effect.name} tool; otherwise it follows from the effect"
        )
    if armable is not None and type(armable) is not bool:
        raise TypeError(
            f"tool {name}: armable must be None, True or False, not {armable!r}"
        )
    if on_invalid is not None and not callable(on_invalid):
        raise TypeError(f"tool {name}: on_invalid must be callable or None")

    def declare(fn: F) -> F:
        where = f"tool {name} ({getattr(fn, '__qualname__', repr(fn))})"
        if not isinstance(fn, FunctionType) or not inspect.iscoroutinefunction(fn):
            raise TypeError(f"{where}: @tool goes on an async def method")
        if _MARK in vars(fn):
            raise TypeError(f"{where}: declared twice")
        parameters = inspect.signature(
            fn, annotation_format=Format.FORWARDREF
        ).parameters.values()
        if len(parameters) != 3 or any(
            p.kind not in _POSITIONAL or p.default is not p.empty for p in parameters
        ):
            raise TypeError(f"{where}: a tool method takes (self, call, args)")
        description = inspect.cleandoc(fn.__doc__ or "")
        if not description:
            raise ValueError(
                f"{where}: needs a docstring: it is the tool's description"
            )
        setattr(
            fn,
            _MARK,
            _Declaration(
                name,
                title,
                description,
                effect,
                always_load,
                fn,
                read_only,
                armable,
                on_invalid,
            ),
        )
        return fn

    return declare


class Driver:
    """One instrument family's driver. See the module docstring.

    Class attributes: ``model`` (what the bench file's ``driver`` names), ``models``
    (the instrument models it serves, one ``ModelRow`` each, no two with the same
    maker, compared case-insensitively, and model), the USB ``vid`` (None when no
    row has a product ID), ``catalog_file`` (in CATALOG_DIR), the untested notice's
    parts (``untested``): ``family_label``, ``checked_text`` (the bench-checked
    models and firmware in words, such as "a 2230-30-1 on firmware 1.15-1.03",
    naming each one, or None when no row has any; written by hand, since its
    article can't be derived) and ``untested_sentence``; and with defaults
    ``stb_mode``, ``output_bearing``, ``local_key`` (the front-panel key that
    returns the instrument to local mode, or None for one with no remote mode),
    ``startup_wait_s``, ``predicates`` (the live predicates ``live_predicates`` can
    establish), ``limits_model`` (the model for each unit's limits, or None),
    ``instructions_paragraph`` (the family's own rules, which the
    server's instructions join after their instrument-neutral text for a bench with
    a unit on the driver; empty for none), ``direct_sequence_s`` (the deadline of a
    direct command's sequence, its snapshots included), ``simulator``, how the
    instrument is reached, and how a quarantine ends.

    How the instrument is reached:

    - ``transport_kind``: ``"usbtmc"`` (the default), found by the table's USB IDs
      and the instrument's ``usb_serial``, or ``"serial"``, through a USB-serial cable
      named by its USB IDs and serial or port, at the configured line settings.
      A serial driver opens its own transport (``open_transport``), sets
      ``line_framing``, has no ``vid`` and no row with a ``pid`` (the IDs are the
      cable's), and uses ``StbMode.NONE``. A serial instrument needs every cable
      and line field in ``config.SERIAL_FIELDS``. A USBTMC instrument takes none
      of them and no ``current_jack``.
    - ``allow_usb_port``: a serial driver can also find the cable by ``usb_port``
      instead of ``usb_serial``. Set ``clear_byte=None`` in the line framing so
      only the identity query goes out on open.
    - ``serial_preview_settings``: a serial driver with limits supplies values
      for ``config.SERIAL_FIELDS`` that it accepts when previewing limits. These
      settings are never written to the bench file or used to open a port.
    - ``line_framing``: a serial family's part of the line settings, which
      ``line_settings_for`` joins to the unit's; None for a USBTMC driver;
    - ``wiring_keys``: the keys every unit's wiring table must have, exactly; None
      for any keys.

    How a quarantine ends:

    - ``quarantine_exit``: ``"safe"``, when bench_safe verifies every output off
      (a unit with outputs), or ``"reenumeration"``, when the unit, which has none,
      comes back on a reset USB link and passes its identity check and on_connect
      (the worker's quarantine incident). A unit with outputs can't have it;
    - ``reauthorize_on_quarantine``: whether the worker re-authorizes the USB device
      once per quarantine, to reset its link (``"reenumeration"`` only);
    - ``quarantine_next_step``: what the user can do about the quarantine, in place of
      the worker's generic words (``"reenumeration"`` only).

    ``simulator(unit, state_file, kill_after, stall_after)`` builds the unit's
    simulated device (for a serial driver, the instrument at the cable's far end);
    ``kill_after`` and ``stall_after`` are test-only (Task 14). A builder that also
    takes a keyword ``clock`` gets the App's monotonic clock, so the device keeps the
    App's time. A function assigned to it is stored as a staticmethod.
    """

    model: ClassVar[str]
    aliases: ClassVar[tuple[str, ...]] = ()
    models: ClassVar[tuple[ModelRow, ...]]
    # None keeps str.strip()'s original whitespace rules for existing families.
    idn_padding: ClassVar[str | None] = None
    vid: ClassVar[str | None]
    catalog_file: ClassVar[str]
    instrument_label: ClassVar[str] = "instrument"  # in notices and error reports
    family_label: ClassVar[str]
    checked_text: ClassVar[str | None]
    untested_sentence: ClassVar[str]
    stb_mode: ClassVar[StbMode] = StbMode.NONE
    output_bearing: ClassVar[bool] = False
    turn_off_suffix: ClassVar[str] = "output_off"
    local_key: ClassVar[str | None] = None
    startup_wait_s: ClassVar[float] = 0.0
    predicates: ClassVar[frozenset[str]] = frozenset()
    instructions_paragraph: ClassVar[str] = ""
    # Builder's number: two snapshots of about thirty queries each (the 2230's), the
    # checks and the command fit well within it.
    direct_sequence_s: ClassVar[float] = 30.0
    quarantine_exit: ClassVar[Literal["safe", "reenumeration"]] = "safe"
    reauthorize_on_quarantine: ClassVar[bool] = False
    quarantine_next_step: ClassVar[str | None] = None
    limits_model: ClassVar[LimitsModel | None] = None
    transport_kind: ClassVar[Literal["usbtmc", "serial"]] = "usbtmc"
    allow_usb_port: ClassVar[bool] = False
    serial_preview_settings: ClassVar[Mapping[str, str | int] | None] = None
    line_framing: ClassVar[LineFraming | None] = None
    wiring_keys: ClassVar[frozenset[str] | None] = None
    simulator: ClassVar[
        Callable[
            [UnitConfig, Path | None, str | None, str | None],
            SimDevice | SimLineDevice,
        ]
        | None
    ] = None

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        for method in _FRAMEWORK:
            if method in vars(cls):
                raise TypeError(_framework_override(cls.__qualname__, method))
        simulator = vars(cls).get("simulator")
        if simulator is not None and not isinstance(simulator, staticmethod):
            if isinstance(simulator, classmethod) or not callable(simulator):
                raise TypeError(
                    f"{cls.__qualname__}.simulator must be a function (instrument,"
                    " state_file, kill_after, stall_after) -> SimDevice, or None, not"
                    f" {simulator!r}"
                )
            cls.simulator = staticmethod(simulator)

    def __init__(
        self, unit: UnitConfig, *, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        """Check the driver class and the unit. ``sleep`` is every wait the driver
        makes, such as settling; the App passes its own (Task 18)."""
        check_driver(type(self))
        aliases = vars(type(self)).get("aliases", Driver.aliases)
        if unit.driver != self.model and unit.driver not in aliases:
            raise ConfigError(
                f"instrument {unit.name} names the {unit.driver!r} driver, not {self.model!r}"
            )
        if not callable(sleep):
            raise TypeError(f"sleep must be callable, not {sleep!r}")
        _check_unit(type(self), unit)
        self.validate_unit(unit)
        self.unit = unit
        self.sleep = sleep

    @classmethod
    def catalog_path(cls) -> Path:
        return CATALOG_DIR / cls.catalog_file

    @classmethod
    def index_path(cls) -> Path:
        """The command index ``command_search`` reads (Task 7), beside the catalog."""
        catalog = cls.catalog_path()
        return catalog.with_name(f"{catalog.stem}.index.json")

    @classmethod
    def row_for(cls, maker: str, model: str) -> ModelRow | None:
        """The row for an ``*IDN?`` maker (compared case-insensitively) and model
        (exactly), or None. ``check_driver`` keeps that pair unique."""
        rows = [
            row
            for row in cls.models
            if row.idn_maker.casefold() == maker.casefold() and row.idn_model == model
        ]
        return rows[0] if len(rows) == 1 else None

    @classmethod
    def rows_for_pid(cls, pid: str) -> tuple[ModelRow, ...]:
        """The rows that could answer on a USB product ID (compared lower-case), in
        table order."""
        wanted = pid.lower()
        return tuple(
            row
            for row in cls.models
            if row.pid is not None and row.pid.lower() == wanted
        )

    @classmethod
    def pids(cls) -> tuple[str, ...]:
        """The table's USB product IDs, lower-case, each once, in table order."""
        return tuple(
            dict.fromkeys(row.pid.lower() for row in cls.models if row.pid is not None)
        )

    @classmethod
    def open_transport(cls, unit: UnitConfig) -> Transport:
        """The transport seam: find the instrument now, by its USB vendor ID, any of
        the table's product IDs and its USB serial, and return a transport to it,
        unopened (Task 5). A family reached another way overrides it."""
        if cls.vid is None:
            raise NotImplementedError(
                f"the {cls.model} driver lists no USB IDs: it opens its own transport"
            )
        return open_usbtmc(cls.vid, cls.pids(), unit.usb_serial, cls.stb_mode)

    @classmethod
    def line_settings_for(cls, unit: UnitConfig) -> LineSettings:
        """A serial unit's line settings: the bench file's, with the family's
        framing. ConfigError for a driver that isn't serial, or a unit that leaves
        one out. No I/O."""
        if cls.transport_kind != "serial" or cls.line_framing is None:
            raise ConfigError(
                f"the {cls.model} driver doesn't reach its instrument over a serial"
                " line, so it has no line settings"
            )
        missing = [name for name in SERIAL_FIELDS if getattr(unit, name) is None]
        if missing:
            raise ConfigError(
                f"instrument {unit.name}: the {cls.model} driver needs the line settings"
                f" {', '.join(missing)}"
            )
        assert unit.baud is not None and unit.data_bits is not None
        assert unit.parity is not None and unit.stop_bits is not None
        assert unit.flow_control is not None
        return LineSettings(
            baud=unit.baud,
            data_bits=unit.data_bits,
            parity=unit.parity,
            stop_bits=unit.stop_bits,
            flow_control=unit.flow_control,
            framing=cls.line_framing,
        )

    @classmethod
    def check_class(cls) -> None:
        """An equipment class's or family's own rules for a driver class, beyond
        ``check_driver``'s: raise TypeError naming what is wrong. ``check_driver``
        calls the one each class in the driver's ancestry defines itself, so a
        subclass that defines its own can't skip a layer's rules: the families'
        first, then each equipment class's (``_check_layers``). A check only
        checks: one that rebinds, adds or deletes a class attribute anywhere in
        the driver's ancestry is refused, and its change undone, whether it
        returns or raises. The base has none."""

    # Hooks: they run on the worker's thread and return plain values.

    def attach(self, services: DriverServices) -> None:
        """Take what the App lends this driver (``DriverServices``): the App calls
        it once, as it starts, after building the driver and its unit's worker and
        before the worker runs anything, so before any tool. A failure is the
        App's notice, never a failed start, and the driver goes on without them.
        Building an App alone (``beamfindd --check``) never calls it. On the event
        loop's thread: no I/O. The base keeps nothing."""

    def validate_unit(self, unit: UnitConfig) -> None:
        """Refuse a unit this driver can't serve, such as limits for a channel it
        lacks, with a ConfigError. The base accepts any."""

    def replace_unit(self, unit: UnitConfig) -> None:
        """Publish a new policy and wiring for the same running instrument."""
        self._check_replacement(unit)
        self.unit = unit

    def _check_replacement(self, unit: UnitConfig) -> None:
        """Check that a candidate can be used by this running driver."""
        old = self.unit
        for field in ("name", "driver", "usb_serial", "instrument_serial"):
            if getattr(unit, field) != getattr(old, field):
                raise ConfigError(
                    f"instrument {old.name}: a running instrument can't change {field}"
                )
        # The cable it was opened through, its line settings and its current input.
        for field in OPTIONAL_FIELDS:
            if getattr(unit, field) != getattr(old, field):
                raise ConfigError(
                    f"instrument {old.name}: a running instrument can't change {field}"
                )
        if unit.limits.keys() != old.limits.keys():
            raise ConfigError(
                f"instrument {old.name}: a running instrument can't change channels"
            )
        _check_unit(type(self), unit)
        self.validate_unit(unit)
        if self.limits_model is not None:
            for channel in unit.limits:
                try:
                    self._read_policy(unit, channel)
                except LimitsError as e:
                    raise ConfigError(f"units.{unit.name}.limits.{e}") from None

    # A channel's limits (§7.3): the bench file's table is the policy, which
    # ``limits_model`` reads; the driver resolves it to the numbers every check
    # bounds a value by, a "none" taken as the channel's rating. Every check reads
    # the unit's limits through these, never the bench file's table itself.

    def policy(self, channel: str) -> ChannelPolicy:
        """``channel``'s limits as the bench file gives them, read by
        ``limits_model`` (a cap the file leaves out reads false). Read afresh each
        time, so it is the unit's policy as it stands."""
        return self._read_policy(self.unit, channel)

    def _read_policy(self, unit: UnitConfig, channel: str) -> ChannelPolicy:
        """``channel``'s table in ``unit``'s limits, read by ``limits_model``: what
        ``policy`` returns, and what ``validate_unit`` checks before the unit is the
        driver's. A field, or a channel, the table leaves out is never taken as
        "none": KeyError for a channel, LimitsError naming a field."""
        model = self.limits_model
        if model is None:
            raise NotImplementedError(self._no_limits())
        table = unit.limits[channel]
        return model.parse(channel, table)

    def resolve(self, channel: str, policy: ChannelPolicy) -> ChannelLimit | LevelRange:
        """The resolver: the bounds ``policy`` (the policy in force, or a proposed
        one) sets on ``channel``, numbers only, each "none" the channel's rating:
        the most volts and amps (``ChannelLimit``), or a signed range at the
        declared load (``LevelRange``), one kind for every channel of the driver.
        That kind is also the kind of its arming grants' entries and of its
        commits' values. A driver with a ``limits_model`` implements it
        (``check_driver``); the base has nothing to resolve."""
        raise NotImplementedError(self._no_limits())

    def ceilings(self, channel: str) -> ChannelLimit | LevelRange:
        """The bounds in force on ``channel``: the resolver on its policy."""
        return self.resolve(channel, self.policy(channel))

    def limit_lines(
        self,
        *,
        policies: Mapping[str, ChannelPolicy] | None = None,
        ranges: Mapping[str, LevelRange] | None = None,
    ) -> list[str]:
        """The lines a person is shown for this instrument's limits, one a channel,
        without the instrument's name: with no argument, the limits in force; with
        ``policies``, those candidate policies (already read by ``limits_model``);
        with ``ranges``, a grant's signed ranges at the declared load. Empty when
        the driver shows its limits no special way (the base, and a supply, whose
        volts and amps show as they are). No I/O."""
        return []

    def grant_notes(
        self, ranges: Mapping[str, LevelRange] | Mapping[str, ChannelLimit]
    ) -> list[str]:
        """The lines ``bench_arm`` requires, word for word, for a grant of
        ``ranges`` on this instrument, signed ranges or the most volts and amps,
        whichever ``resolve`` gives: what the user must see, since an armed call
        is never prompted. Empty when a grant needs none (the base, and a supply).
        A ToolError says why the instrument can't use such a grant. No I/O."""
        return []

    def check_policy(self, channel: str, policy: ChannelPolicy) -> str | None:
        """Why ``policy``, already read by ``limits_model``, can't be ``channel``'s,
        such as a bound above the channel's rating or a channel the unit lacks, or
        None. A driver with a ``limits_model`` implements it (``check_driver``)."""
        raise NotImplementedError(self._no_limits())

    def limit_notices(self) -> list[str]:
        """Standing lines about the unit's limits, from its policy alone, read
        afresh: status and bench_status show them whether or not the unit has ever
        connected, such as a quantity only its rating bounds. The base has none."""
        return []

    def limit_notices_for(self, policies: Mapping[str, ChannelPolicy]) -> list[str]:
        """``limit_notices`` on these policies, for a status that shows one reading
        of the limits everywhere. A driver whose ``limit_notices`` doesn't take
        ``policies`` reads its own."""
        if "policies" in inspect.signature(type(self).limit_notices).parameters:
            return self.limit_notices(policies=policies)
        return self.limit_notices()

    def fixed_outputs(self) -> Mapping[str, str]:
        """The outputs no turn-off reaches, each with the line that says so, which
        bench_safe lists even for an instrument it couldn't reach. The base has
        none."""
        return {}

    def panel_stop(self) -> str:
        """How to stop the instrument without Beamfind, which bench_safe says when it
        couldn't reach it. Empty where the driver has no words for it (the base)."""
        return ""

    def _no_limits(self) -> str:
        return f"the {self.model} driver's instruments have no limits"

    def begin_write(
        self, ctx: SequenceContext, *, turning_off: bool = False
    ) -> list[str]:
        """Put the instrument where writes take effect, before a write sequence's
        first read or write; return the problems found from before this call, such as
        queued errors. Refuse (ToolError) if writes can't proceed; with
        ``turning_off``, a sequence that only turns outputs off proceeds where it
        would otherwise refuse. The base does nothing and finds nothing."""
        return []

    def end_write(self, ctx: SequenceContext) -> None:
        """Undo what ``begin_write`` changed, such as returning to local, at a write
        sequence's end, whether the sequence succeeded or not. ``write_sequence``
        calls it inside ``ctx.cleanup()``, so a deadline overrun still gets it done
        (ruling R27), and skips it once the transport is poisoned.

        It also runs after a ``begin_write`` that refused or failed partway, so it
        must cope with one that didn't finish: nothing sent yet, or remote entered
        with nothing recorded (such as no selection to restore). ``begin_write``
        clears its per-sequence record before its first I/O, so ``end_write`` never
        acts on an earlier sequence's. The base does nothing."""

    def hand_back(self, ctx: SequenceContext) -> None:
        """Hand the front panel back (Design 5.2, remote while held): the worker's own
        item runs it once nobody holds the unit, and at a clean stop. It returns the
        instrument to local mode, recording it with ``ctx.record_remote``, and
        reports a takeover it finds with ``ctx.report_takeover``. A driver with a
        ``local_key`` must implement it. The base has no remote mode: it does
        nothing."""

    def identify(self, ctx: SequenceContext) -> Identity:
        """Check that the instrument is the one the bench file names, from
        ``*IDN?`` (``check_identity``), and return its identity. Nothing is written
        to it before this passes (Design 5.2)."""
        return self.check_identity(ctx.query(IDN_ENTRY))

    def check_identity(self, reply: str) -> Identity:
        """The identity an ``*IDN?`` reply names, if it is this unit's: four fields,
        each stripped; a row of the table for its maker (case-insensitively) and
        model; the bench file's serial; firmware ``parse_firmware`` can read, any
        version; and no ``row_problem``. Otherwise ToolError, naming every field
        that failed. The worker checks every ``*IDN?`` reply on a connection with
        it, so it does no I/O."""
        unit = self.unit.name
        fields = [field.strip(self.idn_padding) for field in reply.split(",")]
        if len(fields) != 4:
            raise ToolError(
                f"{unit}'s *IDN? read {reply!r}, not the four fields maker, model,"
                " serial and firmware",
                unit=unit,
                command="*IDN?",
                next_step=IDENTITY_NEXT_STEP,
            )
        maker, model, serial, field = fields
        wrong = []
        row = self.row_for(maker, model)
        if row is None:
            wrong.append(self._unlisted(maker, model))
        if serial != self.unit.instrument_serial:
            wrong.append(
                f"serial: expected {self.unit.instrument_serial!r}, found {serial!r}"
            )
        firmware = self.parse_firmware(field)
        if not firmware:
            wrong.append(f"firmware: {field!r} doesn't read as a firmware version")
        problem = None if row is None else self.row_problem(row)
        if problem is not None:
            wrong.append(problem)
        if wrong:
            raise ToolError(
                f"{unit} isn't the instrument the bench file names: {'; '.join(wrong)}",
                unit=unit,
                command="*IDN?",
                next_step=IDENTITY_NEXT_STEP,
            )
        return Identity(row, serial, firmware)

    def _unlisted(self, maker: str, model: str) -> str:
        """Why no row fits: the model under another maker, or not listed at all."""
        makers = sorted(
            {row.idn_maker for row in self.models if row.idn_model == model}
        )
        if makers:
            expected = " or ".join(repr(known) for known in makers)
            return f"maker: expected {expected} for model {model!r}, found {maker!r}"
        return f"model {model!r} isn't one this driver lists"

    @classmethod
    def parse_firmware(cls, field: str) -> str | None:
        """The firmware version in ``*IDN?``'s fourth field, as ``bench_checked``
        lists it, or None if the field doesn't read as one, which refuses the
        identity. The base: the field, stripped; None if that's empty. A classmethod,
        so it runs on the driver class with no instance, and reads only class
        attributes."""
        return field.strip() or None

    def row_problem(self, row: ModelRow) -> str | None:
        """Why this unit can't be the row's model, such as a channel layout the bench
        file doesn't give it, or None. Its text joins the identity's refusal. The
        base finds none."""
        return None

    @classmethod
    def untested(cls, identity: Identity) -> str | None:
        """The untested notice for an accepted identity (``untested_notice``, from
        the class's ``family_label``, ``checked_text`` and ``untested_sentence``), or
        None if the driver was checked on a bench with its model and firmware. The
        worker keeps it standing while that identity is the connection's, and puts
        it in the connection's first result. A classmethod, so it runs on the driver
        class with no instance, and reads only class attributes. No I/O."""
        if identity.bench_checked:
            return None
        return untested_notice(
            family=cls.family_label,
            checked=cls.checked_text,
            identity=identity,
            sentence=cls.untested_sentence,
            instrument=cls.instrument_label,
        )

    def connection_notes(self, identity: Identity) -> list[str]:
        """Notes for the first result delivered on each connection, after the
        untested notice, once the connection's first identity is accepted. No I/O.
        The base has none."""
        return []

    def observe_reply(self, ctx: SequenceContext, entry_id: str, reply: str) -> None:
        """Observe a successful catalog query, including direct queries. No I/O."""

    def on_connect(self, ctx: SequenceContext) -> None:
        """A connection generation's protective set-up, once per generation (Task 12).
        The base does nothing."""

    def recover(self, ctx: SequenceContext, error: AmbiguousIO) -> Health:
        """After ambiguous I/O, the only I/O the worker allows; the answer is the
        unit's health (Design 5.2). The base quarantines with no I/O at all: the
        policy for an instrument whose recovery hasn't been tested on the bench."""
        return Health.QUARANTINED

    def make_safe(self, ctx: SequenceContext) -> SafeReport:
        """Request and verify a stop on each switchable output for bench_safe."""
        raise NotImplementedError(f"the {self.model} driver can't turn outputs off")

    def emergency_off(self, ctx: SequenceContext) -> SafeReport:
        """Clear the connection, identify the instrument and request a stop on
        each switchable output without running on_connect first."""
        raise NotImplementedError(f"the {self.model} driver can't turn outputs off")

    def live_predicates(
        self, ctx: SequenceContext, parsed: ParsedCommand
    ) -> dict[str, bool]:
        """The live-state predicates a direct command's refusal depends on, read
        now. A predicate it can't establish is left out, which refuses (Task 6); the
        base establishes none."""
        return {}

    def check_limits(self, ctx: SequenceContext, parsed: ParsedCommand) -> None:
        """Refuse (ToolError) a direct command whose values exceed the bench file's
        limits. The base can't check any, so it refuses every argument that bears on
        safety."""
        safety = [arg.name for arg in parsed.form.args if arg.safety]
        if safety:
            raise ToolError(
                f"{parsed.text!r} sets {', '.join(safety)}, which the {self.model}"
                " driver doesn't check against the bench file's limits",
                unit=self.unit.name,
                command=parsed.text,
                next_step="use the instrument's typed tools",
            )

    def check_parsed(self, parsed: ParsedCommand) -> None:
        """Refuse (ToolError) a parsed direct command this unit can't take whatever
        its state, such as one naming a channel its model lacks. The direct-command
        tools call it once the catalog has accepted the command, before it is
        queued: it has no context and does no I/O. The base refuses nothing."""

    def check_wire(self, form: Form, args: Mapping[str, Any]) -> None:
        """Refuse (ToolError) a command about to be sent: ``form`` with ``args``,
        before it is rendered. The worker calls it first for every command, the
        driver's own, the worker's and direct ones alike, so a refusal comes before
        any byte is written. A backstop to ``check_parsed`` and the driver's own
        checks; no I/O. The base refuses nothing."""

    def before_query(self, ctx: SequenceContext, parsed: ParsedCommand) -> None:
        """Just before a direct query is sent, inside its framing (command_query):
        refuse (ToolError) one the instrument's state, as the framing read it, makes
        unsafe to send, such as one it wouldn't answer. It sends nothing. The base
        refuses nothing."""

    def before_direct(self, ctx: SequenceContext, parsed: ParsedCommand) -> None:
        """Just before a direct set form is sent, inside its write sequence (Task 20):
        forget what the driver tracks that the command may change, so that
        ``end_write`` doesn't rely on it if the sequence fails before reading it
        again. It sends nothing. The base tracks nothing."""

    def before_write(self, ctx: SequenceContext, form: Form) -> None:
        """Just before a write of the caller's goes out: the worker calls it for
        each set form a sequence sends (``ctx.send``, and ``ctx.direct`` for a
        set), once it is checked and rendered and before any of its bytes are
        written. Never for a query, a request, what a framing sends or the
        worker's own I/O (open, identify, on_connect). Its refusal (ToolError)
        stops the command, so a hook that must come before the first change, such
        as a scope's save of its setup, comes there and only once something will
        be written. It may read (``ctx.query``); a write here would come back to
        it. The base does nothing, and an output-bearing driver keeps the base's
        (``check_driver``): there the hook would also come before a turn-off's
        writes, which nothing but a safety problem may stop."""

    def snapshot(self, ctx: SequenceContext) -> dict:
        """The instrument's state as read now, JSON-able. It is also called inside an
        open ``write_sequence`` (Task 20's direct commands take one before and after
        their command): then it reads within that sequence's framing and leaves the
        instrument as it found it, such as its channel selection, raising ToolError
        if it can't. The base reads nothing."""
        return {}

    def direct_snapshot(self, ctx: SequenceContext, parsed: ParsedCommand) -> dict:
        """The state a direct set form's result shows before and after it
        (command_set and command_live), read inside its write sequence as
        ``snapshot`` is, raising ToolError if it can't. A family whose whole state is
        slow to read may read only what ``parsed`` sets. The base: ``snapshot``."""
        return self.snapshot(ctx)

    def collect_errors(self, ctx: SequenceContext) -> list[str]:
        """Read the instrument's error queue; the worker runs it inside
        ``ctx.cleanup()`` at the end of every sequence. The base reads nothing."""
        return []

    def busy_reasons(self, state: UnitState) -> list[str]:
        """Why the unit isn't idle, from its cached state alone (Design 6), such as
        "CH1 on". The base gives its health when it isn't OK, except ABSENT for a
        driver that isn't output-bearing: an unplugged unit with no outputs leaves
        nothing on that a restart could strand. An output-bearing driver that gives
        every reading of its outputs to ``state.read_outputs`` says nothing of
        one that is ``state.unreachable``: the idle check then names each output last
        read on, and lets the others through."""
        if state.health is Health.OK:
            return []
        if state.health is Health.ABSENT and not self.output_bearing:
            return []
        return [f"health {state.health}"]

    def outputs_not_off(self, ctx: SequenceContext) -> list[str]:
        """Each output not read off on a fresh read, one line naming it and why:
        what removing the unit from the bench file needs to be empty. An output
        whose state can't be read counts as not off; a read that fails raises. It
        only reads, as ``snapshot`` does. The base reads nothing: with no outputs it
        gives none, and for an output-bearing driver one line saying its outputs
        can't be read off, so none ever counts as off. bench_file_edit refuses to
        remove a unit whose output-bearing driver doesn't implement it; it isn't
        required (``check_driver``), so a driver written before it still loads."""
        if not self.output_bearing:
            return []
        return [f"{self.model}'s driver can't read its outputs off"]

    def idle_read(self) -> Callable[[SequenceContext], dict | None] | None:
        """The sequence that reads the outputs afresh for the check before a restart,
        so that one turned on at the panel since the last read is seen. The service
        runs it on a unit in good health that nobody holds. It returns the unit's
        stored snapshot, or None if it didn't read, such as with a turn-off waiting.

        A driver with one takes ``trust_off`` in ``busy_reasons``: False means that
        neither such a read nor a continuous hold vouches for the snapshot, so an
        output it has as off counts as unknown. The base has none: the check goes by
        the snapshot as it is."""
        return None

    def service_timer(self) -> TimerHooks | None:
        """The service timer's hooks (``beamfind.service_timer.TimerHooks``) for a
        driver whose outputs Beamfind turns off at a deadline: the App asks every
        driver, makes each such driver's book at start-up, runs its timer loop,
        tells the book of each new connection, keeps the worker's turn-offs
        through a drain and, while its timer runs, stops that worker last. With
        a ``clean_stop`` in the hooks, the App also runs it on the worker as soon
        as the service begins to stop, to turn off what a pending timer covers.
        The base has none: no book, no timer and an ordinary drain."""
        return None

    # Write sequences

    @contextmanager
    def write_sequence(
        self, ctx: SequenceContext, *, turning_off: bool = False
    ) -> Iterator[list[str]]:
        """Frame a write sequence: ``begin_write``, then the body, then ``end_write``
        inside ``ctx.cleanup()`` (ruling R27), so a deadline overrun still gets it
        done. Yields what ``begin_write`` found from before the call. Both hooks run
        inside ``ctx.framing()``: what they set doesn't count as the caller's write
        (Task 31), so a call refused there leaves no automatic lease.

        ``end_write`` runs however the body ends, and also after a ``begin_write``
        that refused partway (it may have entered remote first), so ``end_write``
        copes with a ``begin_write`` that didn't finish. It is skipped once the
        transport is poisoned or closed. If the body is raising, a failing
        ``end_write`` becomes a note on that error rather than replacing it.
        """
        try:
            with ctx.framing():
                found = self.begin_write(ctx, turning_off=turning_off)
            yield found
        except BaseException as error:
            try:
                _end_write_in_cleanup(self, ctx)
            except Exception as failure:  # noqa: BLE001 - kept as a note on the error
                error.add_note(
                    f"{self.unit.name}'s end_write failed too:"
                    f" {type(failure).__name__}: {failure}"
                )
            raise
        _end_write_in_cleanup(self, ctx)

    # Tools

    def tool_specs(self, unit_name: str) -> list[ToolSpec]:
        """This unit's tools, named ``<unit>_<tool>``, sorted by name. Each tool's
        handler is its declared method, bound to this driver; it checks the argument
        and the result are its models'. A PASSIVE tool writes no unit; any other
        writes this one. A tool is read-only when PASSIVE, unless declared
        ``read_only=False`` (it writes Beamfind's own store)."""
        if unit_name != self.unit.name:
            raise ValueError(
                f"the {self.model} driver for {self.unit.name} can't give tools for"
                f" {unit_name}"
            )
        specs = []
        for found in _tools(type(self)):
            declared = found.declaration
            passive = declared.effect is Effect.PASSIVE
            armable = declared.armable
            if armable is None:
                armable = declared.effect is Effect.ENERGIZE
            specs.append(
                ToolSpec(
                    name=f"{unit_name}_{declared.name}",
                    title=declared.title,
                    description=declared.description,
                    input_model=found.input_model,
                    output_model=found.output_model,
                    effect=declared.effect,
                    read_only=passive and declared.read_only is not False,
                    always_load=declared.always_load,
                    handler=_bind(self, f"{unit_name}_{declared.name}", found),
                    unit=unit_name,
                    targets=_writes_nothing if passive else _writes(unit_name),
                    armable=armable,
                    on_invalid=None
                    if declared.on_invalid is None
                    else partial(declared.on_invalid, self),
                )
            )
        return specs


def _end_write_in_cleanup(driver: Driver, ctx: SequenceContext) -> None:
    """``end_write`` inside ``ctx.cleanup()``, unless the transport is poisoned or
    closed. A module function, so no driver can override it."""
    transport = ctx.transport
    if transport is None or transport.poisoned:
        return
    with ctx.cleanup(), ctx.framing():
        driver.end_write(ctx)


def check_driver(cls: type) -> None:
    """Check a driver class whole: its class attributes and hooks, each layer's own
    rules (``_check_layers``), and its tools, with each tool's models resolved.
    Raises TypeError naming the first problem."""
    if not (inspect.isclass(cls) and issubclass(cls, Driver)):
        raise TypeError(f"{cls!r} isn't a Driver subclass")
    _check_framework(cls)
    _check_layers(cls)
    _tools(cls)


def _check_framework(cls: type[Driver]) -> None:
    """The framework's own rules: attributes, hooks, and what a local key or outputs
    require."""
    name = cls.__qualname__
    _check_attributes(cls, name)
    for method in _FRAMEWORK:
        if inspect.getattr_static(cls, method) is not vars(Driver)[method]:
            raise TypeError(_framework_override(name, method))
    _check_hooks(cls, name)
    _check_transport(cls, name)
    if (
        cls.local_key is not None
        and inspect.getattr_static(cls, "hand_back") is vars(Driver)["hand_back"]
    ):
        raise TypeError(
            f"{name} has a local_key ({cls.local_key!r}), so it has a remote mode to"
            " leave: it must implement hand_back"
        )
    if cls.output_bearing:
        missing = [
            hook
            for hook in _OUTPUT_HOOKS
            if inspect.getattr_static(cls, hook) is vars(Driver)[hook]
        ]
        if missing:
            raise TypeError(
                f"{name} is output-bearing, so it must implement {', '.join(missing)}:"
                " the base versions would read as nothing on, no errors and nothing"
                " to frame"
            )
        if (
            inspect.getattr_static(cls, "before_write")
            is not vars(Driver)["before_write"]
        ):
            raise TypeError(
                f"{name} is output-bearing, so it keeps the base before_write: the"
                " hook runs before every write, a turn-off's included, and must"
                " never refuse one or do I/O"
            )
    if cls.limits_model is not None:
        missing = [
            hook
            for hook in _LIMITS_HOOKS
            if inspect.getattr_static(cls, hook) is vars(Driver)[hook]
        ]
        if missing:
            raise TypeError(
                f"{name} has a limits_model, so it must implement {', '.join(missing)}:"
                " only the driver knows its channels' ratings"
            )


def _check_transport(cls: type[Driver], name: str) -> None:
    """How the instrument is reached: a serial driver opens its own transport over
    its framing, with no USB IDs of its own (a unit's are its cable's) and no status
    byte (RS-232 has none); a USBTMC driver has no line framing."""
    if cls.transport_kind == "usbtmc":
        if cls.allow_usb_port:
            raise TypeError(f"{name}.allow_usb_port requires a serial driver")
        if cls.line_framing is not None:
            raise TypeError(
                f"{name} reaches its instrument by USBTMC, so its line_framing must"
                " be None"
            )
        return
    problems = []
    opener = inspect.getattr_static(cls, "open_transport")
    if opener is vars(Driver)["open_transport"]:
        problems.append("override open_transport, to open the instrument's cable")
    elif not _opens_a_unit(opener):
        problems.append(
            "make open_transport a classmethod taking (cls, instrument), as the base's is:"
            f" the worker opens each connection with it, not {opener!r}"
        )
    if cls.line_framing is None:
        problems.append("set line_framing")
    elif cls.allow_usb_port and cls.line_framing.clear_byte is not None:
        problems.append(
            "set clear_byte=None so only *IDN? is sent before identification"
        )
    if cls.vid is not None:
        problems.append(
            f"have vid None, not {cls.vid!r}: the cable's IDs are the instrument's"
        )
    pids = [row.pid for row in cls.models if row.pid is not None]
    if pids:
        problems.append(
            f"have no row with a pid ({', '.join(pids)}): the cable's IDs are the"
            " instrument's"
        )
    if cls.stb_mode is not StbMode.NONE:
        problems.append(
            f"use StbMode.NONE, not {cls.stb_mode!r}: RS-232 has no status byte"
        )
    if problems:
        raise TypeError(f"{name} is a serial driver, so it must {'; '.join(problems)}")


def _opens_a_unit(opener: object) -> bool:
    """Whether ``opener`` is ``open_transport`` as the worker calls it: a classmethod
    whose plain function takes ``(cls, unit)`` and returns plainly."""
    if not isinstance(opener, classmethod):
        return False
    function = opener.__func__
    if not isinstance(function, FunctionType) or (
        inspect.iscoroutinefunction(function)
        or inspect.isasyncgenfunction(function)
        or inspect.isgeneratorfunction(function)
    ):
        return False
    try:
        inspect.signature(function, annotation_format=Format.FORWARDREF).bind(
            None, None
        )
    except TypeError:
        return False
    return True


def _check_unit(cls: type[Driver], unit: UnitConfig) -> None:
    """The framework's rules for a unit on ``cls``, which no driver overrides: the
    cable and line fields its transport needs and no others, and the wiring keys
    the driver declares. ConfigError naming each field."""
    where = f"{cls.instrument_label} {unit.name}"
    if cls.allow_usb_port:
        if unit.usb_port is None and not unit.usb_serial.strip():
            if "usb_serial" in unit.model_fields_set:
                raise ConfigError(f"{where}: give a non-blank usb_serial or usb_port")
            raise ConfigError(f"{where}: give usb_serial or usb_port")
        if unit.usb_port is not None and "usb_serial" in unit.model_fields_set:
            raise ConfigError(
                f"{where}: give either a non-blank usb_serial or usb_port, never both"
            )
    elif unit.usb_port is not None:
        if "usb_serial" not in unit.model_fields_set:
            where = f"units.{unit.name}.usb_serial: Field required. {where}"
        raise ConfigError(
            f"{where}: the {unit.driver} driver needs usb_serial and doesn't accept"
            " usb_port"
        )
    elif "usb_serial" not in unit.model_fields_set:
        raise ConfigError(f"units.{unit.name}.usb_serial: Field required")
    given = [name for name in OPTIONAL_FIELDS if getattr(unit, name) is not None]
    if cls.transport_kind == "serial":
        missing = [name for name in SERIAL_FIELDS if getattr(unit, name) is None]
        if not cls.allow_usb_port and not unit.usb_serial.strip():
            missing.insert(0, "usb_serial (the cable's, which can't be blank)")
        if missing:
            key = "usb_serial or usb_port" if cls.allow_usb_port else "usb_serial"
            raise ConfigError(
                f"{where}: the {cls.model} driver reaches its instrument through a"
                " USB-serial cable, so the bench file must give the cable's usb_vid,"
                f" usb_pid and {key}, and the line settings baud, data_bits,"
                f" parity, stop_bits and flow_control; it leaves out"
                f" {', '.join(missing)}"
            )
        assert cls.line_framing is not None
        supported = cls.line_framing.flow_controls
        if unit.flow_control not in supported:
            raise ConfigError(
                f"{where}: the {cls.model} driver supports flow_control"
                f" {', '.join(map(repr, sorted(supported)))}, not"
                f" {unit.flow_control!r}"
            )
    elif given:
        raise ConfigError(
            f"{where}: the {cls.model} driver reaches its instrument by USBTMC, so"
            f" the bench file can't give {', '.join(given)}"
        )
    elif not unit.usb_serial.strip():
        raise ConfigError(f"{where}: usb_serial can't be blank")
    if cls.wiring_keys is not None and unit.wiring.keys() != cls.wiring_keys:
        wanted = ", ".join(sorted(cls.wiring_keys))
        extra = sorted(unit.wiring.keys() - cls.wiring_keys)
        absent = sorted(cls.wiring_keys - unit.wiring.keys())
        parts = []
        if absent:
            parts.append(f"leaves out {', '.join(absent)}")
        if extra:
            parts.append(f"has {', '.join(extra)}, which it doesn't take")
        raise ConfigError(
            f"{where}: the {cls.model} driver's wiring takes exactly the keys"
            f" {wanted}; the bench file {' and '.join(parts)}"
        )


# The equipment classes (``equipment_class``), such as ScopeDriver.
_EQUIPMENT_CLASSES: set[type] = set()


def equipment_class[T: type](cls: T) -> T:
    """Mark ``cls`` as an equipment class: a Driver subclass that names no model and
    that families subclass, such as ScopeDriver. Its ``check_class`` is the
    framework's, run after every family's (``_check_layers``)."""
    if not (inspect.isclass(cls) and issubclass(cls, Driver)) or "model" in vars(cls):
        raise TypeError(f"{cls!r} isn't a Driver subclass that names no model")
    _EQUIPMENT_CLASSES.add(cls)
    return cls


def _check_layers(cls: type[Driver]) -> None:
    """Each layer's own rules: the ``check_class`` each class in the driver's
    ancestry defines itself, so whatever a subclass defines, every layer's run.

    Each is checked before any runs, one a subclass shadows included: a classmethod
    whose function returns plainly, since an async or generator one would never run
    its body. The families' run first, the base-most family first; then the
    framework's layers (Driver's and each equipment class's), so an equipment
    class's rules have the last word. Each only checks (``_run_check``): one that
    rebinds, adds or deletes an attribute of any class in the driver's ancestry is
    refused, naming itself and what it changed, and the change is undone however
    the check ends, so no layer can undo what another accepted by accident, nor
    leave a change behind for a driver loaded later. Driver code is trusted: the
    snapshot catches an accidental rebinding, not a check that sets out to change a
    class some other way, such as through ``__bases__`` or inside a value."""
    layers = []
    for klass in reversed(cls.__mro__):
        own = vars(klass).get("check_class")
        if own is None:
            continue
        function = own.__func__ if isinstance(own, classmethod) else None
        if not inspect.isfunction(function) or (
            inspect.iscoroutinefunction(function)
            or inspect.isasyncgenfunction(function)
            or inspect.isgeneratorfunction(function)
        ):
            raise TypeError(
                f"{klass.__qualname__}.check_class must be a classmethod that"
                f" returns plainly (not async, not a generator), not {own!r}"
            )
        layers.append((klass is Driver or klass in _EQUIPMENT_CLASSES, klass, function))
    for framework in (False, True):
        for is_framework, layer, function in layers:
            if is_framework is framework:
                _run_check(cls, layer, function)


# Filled in by Python itself the first time a class's annotations are read, so a
# check that reads them hasn't changed the class. Reading them also sets
# ``__annotate_func__`` to None on a class that declares none in its own body
# (``_lazily_filled``); any other change to it still counts.
_LAZY_ATTRIBUTES = frozenset({"__annotations_cache__"})


def _lazily_filled(name: str, was: object, now: object) -> bool:
    """Whether ``name`` went from ``was`` to ``now`` only because Python filled it
    in as a class's annotations were read."""
    return name in _LAZY_ATTRIBUTES or (
        name == "__annotate_func__" and was is _MISSING and now is None
    )


def _attributes(cls: type) -> dict[type, dict[str, object]]:
    """The attributes each class in ``cls``'s ancestry defines itself, as they are
    now: each attribute's own object, so a rebinding shows."""
    return {klass: dict(vars(klass)) for klass in cls.__mro__}


def _run_check(cls: type, layer: type, function: Callable[[type], None]) -> None:
    """Run ``layer``'s check_class on ``cls`` and leave every class in ``cls``'s
    ancestry as it was before, however the check ends. One that rebound, added or
    deleted an attribute of one is refused with a TypeError naming each change: if
    the check raised an error of its own, that error is the refusal's cause. An
    interrupt stays an interrupt."""
    before = _attributes(cls)
    try:
        function(cls)
    except Exception as error:
        _refuse_changes(layer, _undo_changes(before), cause=error)
        raise
    except BaseException:
        _undo_changes(before)
        raise
    _refuse_changes(layer, _undo_changes(before))


def _undo_changes(before: dict[type, dict[str, object]]) -> list[tuple[type, str]]:
    """Put back each attribute rebound, added or deleted since ``before``
    (``_attributes``) in the classes it holds, and return each, in order."""
    changed = [
        (klass, name)
        for klass, was in before.items()
        for name in sorted(was.keys() | vars(klass).keys())
        if was.get(name, _MISSING) is not vars(klass).get(name, _MISSING)
        and not _lazily_filled(
            name, was.get(name, _MISSING), vars(klass).get(name, _MISSING)
        )
    ]
    for klass, name in changed:
        if name in before[klass]:
            setattr(klass, name, before[klass][name])
        else:
            delattr(klass, name)
    return changed


def _refuse_changes(
    layer: type, changed: list[tuple[type, str]], cause: Exception | None = None
) -> None:
    if not changed:
        return
    names = ", ".join(f"{klass.__qualname__}.{name}" for klass, name in changed)
    raise TypeError(
        f"{layer.__qualname__}.check_class changed {names}: a check_class only checks"
        " the class, so that no layer can undo what another accepted"
    ) from cause


# Driver's own methods, which a driver doesn't override: tools come only from @tool
# declarations, and every write sequence is framed the one way.
_FRAMEWORK = ("tool_specs", "write_sequence")


def _framework_override(name: str, method: str) -> str:
    return (
        f"{name} overrides {method}, which drivers don't: tools are declared with"
        " @tool, and writes are framed by begin_write and end_write"
    )


# What check_driver wants of each class attribute.
def _idn_field(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and value == value.strip()
        and "," not in value
    )


def _number(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _words(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _model_row(row: object) -> bool:
    return (
        isinstance(row, ModelRow)
        and _idn_field(row.idn_maker)
        and _idn_field(row.idn_model)
        and (
            row.pid is None
            or (isinstance(row.pid, str) and USB_ID.fullmatch(row.pid) is not None)
        )
        and type(row.name_seen) is bool
        and isinstance(row.bench_checked, frozenset)
        and all(map(_idn_field, row.bench_checked))
    )


_IDN_FIELD = "an *IDN? field: text, with no commas or surrounding spaces"
_ATTRIBUTES: dict[str, tuple[str, Callable[[Any], bool]]] = {
    "model": (
        (
            "lower-case letters, digits and underscores, starting with a letter (at"
            " most 32)"
        ),
        lambda v: isinstance(v, str) and MODEL_NAME.fullmatch(v) is not None,
    ),
    "models": (
        (
            "a non-empty tuple of ModelRow, each with idn_maker and idn_model"
            f" {_IDN_FIELD}, pid four hex digits or None, name_seen True or False,"
            f" and bench_checked a frozenset, each {_IDN_FIELD}"
        ),
        lambda v: isinstance(v, tuple) and bool(v) and all(map(_model_row, v)),
    ),
    "vid": (
        "four hex digits, or None when no row has a pid",
        lambda v: v is None or (isinstance(v, str) and USB_ID.fullmatch(v) is not None),
    ),
    "catalog_file": (
        "a .json file's name, with no folder",
        lambda v: isinstance(v, str) and CATALOG_FILE.fullmatch(v) is not None,
    ),
    "family_label": (
        "non-empty text: the family's name in the untested notice",
        _words,
    ),
    "checked_text": (
        (
            "None or non-empty text: what the driver was checked with on a bench, in"
            " the untested notice"
        ),
        lambda v: v is None or _words(v),
    ),
    "untested_sentence": (
        "non-empty text: the driver's own sentence in the untested notice",
        _words,
    ),
    "stb_mode": ("a StbMode", lambda v: isinstance(v, StbMode)),
    "output_bearing": ("True or False", lambda v: type(v) is bool),
    "local_key": (
        "None or non-empty text",
        lambda v: v is None or (isinstance(v, str) and bool(v.strip())),
    ),
    "startup_wait_s": ("a finite number of seconds, not negative", _number),
    "predicates": (
        "a frozenset of predicate names",
        lambda v: isinstance(v, frozenset) and all(isinstance(p, str) and p for p in v),
    ),
    "instructions_paragraph": (
        "text: the family's paragraph in the server's instructions, or empty",
        lambda v: isinstance(v, str),
    ),
    "direct_sequence_s": (
        "a positive, finite number of seconds",
        lambda v: _number(v) and v > 0,
    ),
    "quarantine_exit": (
        '"safe" or "reenumeration"',
        lambda v: v in ("safe", "reenumeration"),
    ),
    "reauthorize_on_quarantine": ("True or False", lambda v: type(v) is bool),
    "quarantine_next_step": (
        "None or non-empty text",
        lambda v: v is None or _words(v),
    ),
    "limits_model": (
        "None or a LimitsModel",
        lambda v: v is None or isinstance(v, LimitsModel),
    ),
    "transport_kind": ('"usbtmc" or "serial"', lambda v: v in ("usbtmc", "serial")),
    "allow_usb_port": ("True or False", lambda v: type(v) is bool),
    "serial_preview_settings": (
        "None or a mapping with the cable IDs and line settings in SERIAL_FIELDS",
        lambda v: (
            v is None or (isinstance(v, Mapping) and set(v) == set(SERIAL_FIELDS))
        ),
    ),
    "line_framing": (
        "None or a LineFraming",
        lambda v: v is None or isinstance(v, LineFraming),
    ),
    "wiring_keys": (
        (
            "None, or a frozenset of keys, each lower-case letters, digits and"
            " underscores, starting with a letter"
        ),
        lambda v: (
            v is None
            or (
                isinstance(v, frozenset)
                and all(isinstance(k, str) and WIRING_KEY.fullmatch(k) for k in v)
            )
        ),
    ),
}
_MISSING = object()


def _check_attributes(cls: type[Driver], name: str) -> None:
    for attribute, (wanted, valid) in _ATTRIBUTES.items():
        value = getattr(cls, attribute, _MISSING)
        if value is _MISSING:
            raise TypeError(f"{name}.{attribute} must be {wanted}; it is missing")
        if not valid(value):
            raise TypeError(f"{name}.{attribute} must be {wanted}, not {value!r}")
    _check_models(cls, name)
    _check_quarantine_exit(cls, name)
    simulator = inspect.getattr_static(cls, "simulator")
    if simulator is not None and not (
        isinstance(simulator, staticmethod) and callable(simulator.__func__)
    ):
        raise TypeError(
            f"{name}.simulator must be a staticmethod or None, not {simulator!r}"
        )


def _check_quarantine_exit(cls: type[Driver], name: str) -> None:
    """A quarantine ends by re-enumeration only for a unit without outputs, whose
    quarantine bench_safe never visits; only such a unit is re-authorized, or has
    its own words for the quarantine. A unit with outputs leaves it when bench_safe
    verifies them off, which is what its quarantine's words say."""
    if cls.quarantine_exit == "reenumeration":
        if cls.output_bearing:
            raise TypeError(
                f"{name} is output-bearing, so its quarantine_exit must be 'safe': a"
                " quarantine on an instrument with outputs ends only when bench_safe verifies"
                " them off"
            )
        return
    for attribute in ("reauthorize_on_quarantine", "quarantine_next_step"):
        if getattr(cls, attribute) not in (False, None):
            raise TypeError(
                f"{name}.{attribute} is only for a quarantine_exit of"
                " 'reenumeration'; its quarantine ends with bench_safe"
            )


def _check_models(cls: type[Driver], name: str) -> None:
    """The table, once each row is well formed: each (maker, compared
    case-insensitively, and model) at most once, as ``row_for`` finds them, and a
    ``vid`` whenever a row has a pid."""
    seen: dict[tuple[str, str], ModelRow] = {}
    for row in cls.models:
        key = (row.idn_maker.casefold(), row.idn_model)
        if key in seen:
            raise TypeError(
                f"{name}.models lists maker {row.idn_maker!r} and model"
                f" {row.idn_model!r} twice ({seen[key]!r} and {row!r}): *IDN? couldn't"
                " tell them apart"
            )
        seen[key] = row
    pids = cls.pids()
    if cls.vid is None and pids:
        raise TypeError(
            f"{name}.vid must be four hex digits, since rows have the product IDs"
            f" {', '.join(pids)}; it is None"
        )
    _check_checked_text(cls, name)


def _check_checked_text(cls: type[Driver], name: str) -> None:
    """``checked_text`` against the table: None exactly when no row has a
    bench-checked firmware, and otherwise naming each bench-checked row's model and
    each of that row's firmware."""
    named = [
        part
        for row in cls.models
        if row.bench_checked
        for part in (row.idn_model, *sorted(row.bench_checked))
    ]
    text = cls.checked_text
    if text is None:
        if named:
            raise TypeError(
                f"{name}.checked_text is None, but rows have bench-checked firmware:"
                f" it must name {', '.join(map(repr, named))}"
            )
        return
    if not named:
        raise TypeError(
            f"{name}.checked_text is {text!r}, but no row has a bench-checked"
            " firmware: it must be None"
        )
    missing = [part for part in named if part not in text]
    if missing:
        raise TypeError(
            f"{name}.checked_text, {text!r}, must name every bench-checked model and"
            f" firmware: it leaves out {', '.join(map(repr, missing))}"
        )


# Each hook, with the parameters after self (or cls) its signature must take:
# positional, then keyword.
_HOOKS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "check_class": ((), ()),
    "attach": (("services",), ()),
    "validate_unit": (("unit",), ()),
    "replace_unit": (("unit",), ()),
    "policy": (("channel",), ()),
    "resolve": (("channel", "policy"), ()),
    "ceilings": (("channel",), ()),
    "check_policy": (("channel", "policy"), ()),
    "limit_notices": ((), ()),
    "fixed_outputs": ((), ()),
    "panel_stop": ((), ()),
    "limit_lines": ((), ("policies", "ranges")),
    "grant_notes": (("ranges",), ()),
    "begin_write": (("ctx",), ("turning_off",)),
    "end_write": (("ctx",), ()),
    "hand_back": (("ctx",), ()),
    "identify": (("ctx",), ()),
    "check_identity": (("reply",), ()),
    "parse_firmware": (("field",), ()),
    "row_problem": (("row",), ()),
    "untested": (("identity",), ()),
    "connection_notes": (("identity",), ()),
    "observe_reply": (("ctx", "entry_id", "reply"), ()),
    "on_connect": (("ctx",), ()),
    "recover": (("ctx", "error"), ()),
    "make_safe": (("ctx",), ()),
    "emergency_off": (("ctx",), ()),
    "live_predicates": (("ctx", "parsed"), ()),
    "check_limits": (("ctx", "parsed"), ()),
    "check_parsed": (("parsed",), ()),
    "check_wire": (("form", "args"), ()),
    "before_query": (("ctx", "parsed"), ()),
    "before_direct": (("ctx", "parsed"), ()),
    "before_write": (("ctx", "form"), ()),
    "snapshot": (("ctx",), ()),
    "direct_snapshot": (("ctx", "parsed"), ()),
    "collect_errors": (("ctx",), ()),
    "busy_reasons": (("state",), ()),
    "outputs_not_off": (("ctx",), ()),
    "idle_read": ((), ()),
    "line_settings_for": (("unit",), ()),
}
# The hooks that are classmethods, so they can run on the driver class with no
# instance (the setup assistant builds the untested notice for a device that isn't a
# unit yet; check_driver checks a class). Every other hook is a plain method.
_CLASS_HOOKS = frozenset(
    {"parse_firmware", "untested", "check_class", "line_settings_for"}
)
# The hooks an output-bearing driver must implement itself: the base versions would
# read as "nothing on", "no errors" and "nothing to frame".
_OUTPUT_HOOKS = (
    "make_safe",
    "emergency_off",
    "snapshot",
    "busy_reasons",
    "collect_errors",
    "begin_write",
    "end_write",
)
# The hooks a driver with a limits_model must implement itself: the base has no
# ratings to resolve "none" by, or to check a policy against.
_LIMITS_HOOKS = ("resolve", "check_policy")


def _check_hooks(cls: type[Driver], name: str) -> None:
    for hook, (positional, keywords) in _HOOKS.items():
        value = inspect.getattr_static(cls, hook)
        where = f"{name}.{hook}"
        if hook in _CLASS_HOOKS:
            if not isinstance(value, classmethod):
                raise TypeError(
                    f"{where} must be a classmethod, so it runs on the driver class"
                    f" with no instance, not {value!r}"
                )
            value = value.__func__
            first = "cls"
        else:
            first = "self"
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
        arguments = [None] * len(positional)
        try:
            # Callable with the positionals alone, so every keyword is optional, and
            # with the keywords too.
            signature.bind(None, *arguments)
            signature.bind(None, *arguments, **dict.fromkeys(keywords))
        except TypeError:
            shape = ", ".join(
                (first, *positional, *(["*"] if keywords else []), *keywords)
            )
            raise TypeError(f"{where} must take ({shape}), not {signature}") from None


def _declaration(value: object) -> _Declaration | None:
    """The @tool declaration on a class attribute, also when a staticmethod, a
    classmethod, a property or a wrapper hides it."""
    for candidate in (
        value,
        getattr(value, "__func__", None),
        getattr(value, "fget", None),
        getattr(value, "__wrapped__", None),
    ):
        declaration = getattr(candidate, _MARK, None)
        if isinstance(declaration, _Declaration):
            return declaration
    return None


def tool_effects(cls: type[Driver]) -> dict[str, Effect]:
    """Each tool ``cls`` declares, by its own name (the suffix after a unit's), with
    its effect. Raises TypeError as ``check_driver`` does for a malformed tool."""
    return {found.declaration.name: found.declaration.effect for found in _tools(cls)}


def _tools(cls: type[Driver]) -> list[_Tool]:
    """The tools ``cls`` declares, sorted by name, with their models resolved.

    Raises TypeError for an attribute that hides a declared tool without declaring
    its own (an undeclared override), a declaration that isn't the plain function
    in the class (wrapped, or in a staticmethod), two tools with one name, and an
    ``armable`` other than None, or False on an ENERGIZE tool.
    """
    attributes = sorted(
        {
            attribute
            for klass in cls.__mro__
            for attribute, value in vars(klass).items()
            if _declaration(value) is not None
        }
    )
    found: dict[str, tuple[str, _Tool]] = {}
    for attribute in attributes:
        value = inspect.getattr_static(cls, attribute)
        where = f"{cls.__qualname__}.{attribute}"
        declaration = _declaration(value)
        if declaration is None:
            raise TypeError(f"{where} overrides a tool without declaring it with @tool")
        if not isinstance(value, FunctionType):
            raise TypeError(
                f"{where}: a tool is a plain async def method, not"
                f" {type(value).__name__}"
            )
        if declaration.fn is not value:
            raise TypeError(f"{where} wraps its @tool declaration: put @tool outermost")
        if declaration.name in found:
            raise TypeError(
                f"{found[declaration.name][0]} and {where} both declare the tool"
                f" {declaration.name!r}"
            )
        armable = declaration.armable
        if armable is not None and not (
            armable is False and declaration.effect is Effect.ENERGIZE
        ):
            raise TypeError(
                f"{where}: armable={armable!r} on a {declaration.effect.name} tool;"
                " an ENERGIZE tool is armable unless it declares armable=False, and"
                " no other tool is"
            )
        found[declaration.name] = (where, _resolve(where, declaration))
    return [found[name][1] for name in sorted(found)]


def _resolve(where: str, declaration: _Declaration) -> _Tool:
    """The tool's models, from its annotations resolved now."""
    fn = declaration.fn
    try:
        hints = typing.get_type_hints(fn)
    except Exception as e:
        raise TypeError(
            f"{where}: its annotations don't resolve: {type(e).__name__}: {e}"
        ) from e
    names = list(inspect.signature(fn, annotation_format=Format.FORWARDREF).parameters)
    if len(names) != 3:
        raise TypeError(f"{where}: a tool method takes (self, call, args)")
    _, call, args = names
    if hints.get(call) is not CallContext:
        raise TypeError(
            f"{where}: {call} must be annotated CallContext, not {hints.get(call)!r}"
        )
    input_model = hints.get(args)
    if not _is_subclass(input_model, BaseModel):
        raise TypeError(
            f"{where}: {args} must be annotated with a pydantic BaseModel, not"
            f" {input_model!r}"
        )
    output_model = hints.get("return")
    if not _is_subclass(output_model, ToolResult):
        raise TypeError(
            f"{where} must return a ToolResult subclass, not {output_model!r}"
        )
    for kind, model in (("input", input_model), ("output", output_model)):
        try:
            schema = model.model_json_schema()
        except Exception as e:  # such as a forward reference left over
            raise TypeError(
                f"{where}: its {kind} model {model.__name__} has no JSON schema:"
                f" {type(e).__name__}: {e}"
            ) from e
        if schema.get("type") != "object":
            raise TypeError(
                f"{where}: its {kind} model {model.__name__} must have an object at"
                f" its schema's root, not {schema.get('type')!r}"
            )
        if kind == "input":
            loose = _accepts_unknown_keys(model, schema)
            if loose:
                raise TypeError(
                    f"{where}: its input accepts unknown keys in {', '.join(loose)}:"
                    " the arguments the user approves must be the ones the server"
                    " acts on, so tool inputs subclass ToolInput (extra='forbid'),"
                    " nested models included"
                )
    return _Tool(declaration, input_model, output_model)


def _accepts_unknown_keys(model: type[BaseModel], schema: dict) -> list[str]:
    """The objects in an input's JSON schema that don't refuse unknown keys: the
    root and each model it defines (``$defs``). The root model's own configuration
    must refuse them too, so validation agrees with the schema."""
    loose = []
    if (
        schema.get("additionalProperties") is not False
        or model.model_config.get("extra") != "forbid"
    ):
        loose.append(model.__name__)
    for name, definition in schema.get("$defs", {}).items():
        if (
            definition.get("type") == "object"
            and definition.get("additionalProperties") is not False
        ):
            loose.append(name)
    return loose


def _is_subclass(value: object, cls: type) -> bool:
    return inspect.isclass(value) and issubclass(value, cls)


def _bind(
    driver: Driver, name: str, found: _Tool
) -> Callable[[CallContext, BaseModel], Awaitable[ToolResult]]:
    """The declared function bound to ``driver``, checking what goes in and out."""
    method = found.declaration.fn.__get__(driver, type(driver))
    input_model, output_model = found.input_model, found.output_model

    async def handler(call: CallContext, args: BaseModel) -> ToolResult:
        if not isinstance(args, input_model):
            raise TypeError(
                f"{name} takes {input_model.__name__}, not {type(args).__name__}"
            )
        result = await method(call, args)
        if not isinstance(result, output_model):
            raise TypeError(
                f"{name} returned {type(result).__name__}, not {output_model.__name__}"
            )
        return result

    handler.__qualname__ = handler.__name__ = name
    return handler


def _writes_nothing(args: BaseModel) -> list[str]:
    return []


def _writes(unit_name: str) -> Callable[[BaseModel], list[str]]:
    def targets(args: BaseModel) -> list[str]:
        return [unit_name]

    return targets
