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
  scope's).
  The loader runs it on every driver before any is used, and every driver's
  construction runs it again.
- **Services.** ``attach`` hands a driver what the App lends it beyond its
  sequences (``DriverServices``), once, as the App starts.
"""

import base64
import dataclasses
import inspect
import logging
import math
import re
import time
import typing
from annotationlib import Format
from collections.abc import (
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
)
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, replace
from dataclasses import field as field_of
from functools import partial
from pathlib import Path
from types import FunctionType
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Literal

import anyio
import anyio.to_thread
from mcp_types import ImageContent
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator

from beamfind.arming import LevelRange
from beamfind.bridge import is_turn_off
from beamfind.catalog.model import PROFILE_NAME, Form
from beamfind.catalog.scpi import ParsedCommand
from beamfind.config import (
    AR488_LINK,
    AR488_LINK_IS,
    BAUD_RATES,
    BEHIND_ADAPTER,
    CAN_FAIL,
    ENTRY_KINDS,
    IDN_FIELD,
    LINE_FIELDS,
    OPTIONAL_FIELDS,
    RESERVED_UNIT_NAMES,
    SERIAL_FIELDS,
    UNIT_NAME,
    ChannelLimit,
    ConfigError,
    EntryKind,
    Kind,
    UnitConfig,
    usbgpib_link,
)
from beamfind.effects import MARKED_EFFECTS, Effect
from beamfind.journal import Journal, public_id
from beamfind.limits import ChannelPolicy, LimitsError, LimitsModel
from beamfind.sim.kernel import SimDevice
from beamfind.sim.serial_port import SimLineDevice
from beamfind.sim.vxi11 import SimGateway
from beamfind.transports.base import (
    AmbiguousIO,
    ContractViolation,
    DeviceGone,
    Transport,
)
from beamfind.transports.discovery import DeviceNode
from beamfind.transports.open import (
    Ar488,
    Link,
    Serial,
    UsbGpib,
    Usbtmc,
    Vxi11,
    kind_of,
    kinds_of,
    link_of,
    link_untried,
)
from beamfind.transports.serial import (
    LineFraming,
    LineSettings,
    SerialTransport,
    _clear_name,
)
from beamfind.transports.usbtmc import StbMode, UsbtmcTransport
from beamfind.words import described, listed
from beamfind.workers import (
    ASKS_EACH_TIME,
    FROM_MANUAL,
    IDENTITY,
    IDN_ENTRY,
    TURN_OFF_FALLBACK,
    TURN_OFF_UNTESTED,
    UNTESTED,
    Authority,
    Health,
    Priority,
    ReadMark,
    SequenceContext,
    UnitState,
)

if TYPE_CHECKING:
    from beamfind.app import App, SessionInfo
    from beamfind.service_timer import TimerHooks

log = logging.getLogger(__name__)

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
SHEET_NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
# A key of a unit's wiring table that a driver declares (``wiring_keys``).
WIRING_KEY = re.compile(r"[a-z][a-z0-9_]*")
USB_ID = re.compile(r"[0-9a-fA-F]{4}")
CATALOG_FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\.json")

# What an identity refusal gives as the next step. (The base identify reads
# IDN_ENTRY in every catalog, which is IEEE 488.2's *IDN? but for a family that
# declares another ``IdentitySequence.question``.)
IDENTITY_NEXT_STEP = (
    "check that the bench file's entry, with its driver and serials, is for the"
    " instrument that's connected there; a model the driver doesn't list is refused"
)

SHOWN_NAME = 40  # the most that's shown of a maker's, a model's or a firmware's name


def shown_name(field: str) -> str | None:
    """A name that a device gives itself, cut to what is shown, or None for one that can't
    be. Claude reads it, and whoever answers has chosen it."""
    return field[:SHOWN_NAME] if field.isascii() and field.isprintable() else None


# Where a request for a new model goes.
SUPPORT_FORM = (
    "https://github.com/timothybrown/beamfind/issues/new?template=please-support.yml"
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


class TurnOffArgs(ToolInput):
    """The outputs a turn-off names. It is never refused for their shape: one name may
    come bare, and ``Driver.own_stop`` reads the rest."""

    channels: list[str] | None = None

    @field_validator("channels", mode="before")
    @classmethod
    def _one_name(cls, value: object) -> object:
        return [value] if isinstance(value, str) else value


@dataclass(frozen=True)
class Shown:
    """A reading as the door gives it: a number with its unit, or a ``text``. Without
    ``read_at`` it's as old as the start of its call."""

    name: str
    value: float | None = None
    unit: str | None = None
    text: str | None = None
    output: str | None = None
    read_at: float | None = None
    may_be_older: bool = False
    resolution: float | None = None  # the step of its last digit, in the same unit


class ToolResult(BaseModel):
    """What a tool returns: every tool's output model subclasses it. The worker adds
    its notes, such as the instrument's errors, to ``notes``.

    A tool may attach images (``attach_image``), which the server sends after the
    summary as MCP image content (``extra_content``). They're kept in a private
    attribute, so they never reach the structured result, the summary or the output
    schema the tool list gives."""

    notes: list[str] = []
    _images: tuple[ImageContent, ...] = PrivateAttr(default=())
    # Set by the worker as it hands the result back, for ``Kept``.
    _mark: ReadMark | None = PrivateAttr(default=None)
    # Settings read in the call that the result doesn't tell Claude, for ``to_show``.
    _shown: tuple[Shown, ...] = PrivateAttr(default=())

    def to_show(self) -> list[Shown]:
        """What this result read, for a page or a lamp to show (``view.py``). After a
        turn-on or a change that's the settings alone: what was measured right after may
        still be settling."""
        return list(self._shown)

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
    # Those whose own switch read off in this stop, and which only a mode chosen at the
    # panel keeps unknown. No further OFF can change that.
    _held: set[str] = PrivateAttr(default_factory=set)

    def to_go_on_with(self, names: Iterable[str]) -> list[str]:
        """Those of ``names`` that another try could still turn off."""
        left = [name for name in names if self.outputs.get(name) != "off"]
        return [name for name in left if name not in self._held]


def live_in(snapshot: dict | None, name: str) -> OutputState:
    """An output's state in a driver's snapshot: unknown unless that says on or off."""
    channels = snapshot.get("channels") if snapshot is not None else None
    entry = channels.get(name) if isinstance(channels, dict) else None
    live = entry.get("live") if isinstance(entry, dict) else None
    return live if live in ("on", "off") else "unknown"


def stopped_answering(report: SafeReport, ctx: SequenceContext) -> None:
    """The instrument stopped answering after its outputs were read: report each one
    that read off as unknown, unless recovery went well and read it again. One that
    read on stays on, unless its reply may have been another question's
    (``ctx.out_of_step``). Once any has changed, the details of every output that wasn't
    read again say that its reading is from before."""
    unit, doubt = ctx.unit, ctx.out_of_step
    report._held.clear()
    # After a failed recovery the snapshot can still be the one from before.
    now = unit.snapshot if unit.health is Health.OK else None
    lost = doubt or "read off, then stopped answering before the check finished"
    changed = []
    old = {}
    for name, state in report.outputs.items():
        live = live_in(now, name)
        reading = report.details.get(name, state)
        if (state == "off" and live != "off") or (state == "on" and doubt):
            changed.append(name)
            report.outputs[name] = live
            old[name] = f"{live}: {lost}. The reading was: {reading}"
        elif live == "unknown":
            old[name] = f"{state}, read before it stopped answering: {reading}"
    if changed:
        report.details.update(old)
        # A line about the voltage left on an output that's off no longer holds.
        off = tuple(f"{name} is off" for name in changed)
        report.notes = [note for note in report.notes if not note.startswith(off)]
        if not doubt:  # which has a note of its own
            report.notes.append(f"{listed(changed)} {lost}")


@dataclass(frozen=True)
class ModelRow:
    """One instrument model a driver serves, as ``*IDN?`` names it.

    ``idn_maker`` and ``idn_model`` are ``*IDN?``'s first two fields (the maker is
    compared case-insensitively); ``pid`` is its USB product ID, or None for an
    instrument reached through a USB-serial cable, whose USB ID is the cable's;
    ``name_seen`` says the name was seen on a real unit, not inferred from the
    manual; ``bench_checked`` holds the firmware versions, as ``parse_firmware``
    gives them, the driver was checked with on a bench (empty for none). A family
    subclasses it for its own data, such as a supply's channels.

    ``from_manual`` says that the model's commands were taken from its manual, as
    nobody on the project owns one. An instrument on a firmware that isn't in
    ``bench_checked`` is then held to stricter rules (``Identity.unconfirmed``). Such a
    row needs a ``profile``, by which the catalog cites the manual's pages.

    ``not_by_usb`` is for a model that the driver reaches only by its network port,
    though it reaches others by USB. Setup then doesn't offer it by USB."""

    idn_maker: str
    idn_model: str
    pid: str | None
    name_seen: bool
    bench_checked: frozenset[str]
    from_manual: Annotated[bool, Field(exclude_if=lambda given: not given)] = (
        dataclasses.field(default=False, kw_only=True)
    )
    not_by_usb: Annotated[bool, Field(exclude_if=lambda given: not given)] = (
        dataclasses.field(default=False, kw_only=True)
    )

    @property
    def supported(self) -> bool:
        """Whether Beamfind can use the model. False for one it only recognises, which
        setup leaves out of its list of supported models."""
        return True

    def channel_names(self) -> tuple[str, ...]:
        """The model's channels, which setup offers with it. The base names none."""
        return ()


@dataclass(frozen=True)
class OptionPair:
    """Two drivers for the same models, ``without`` an option and ``with_it``, where asking
    the instrument for that option isn't safe. ``ask`` is setup's question to the user."""

    without: str
    with_it: str
    ask: str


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

    # untested: from-manual
    @property
    def unconfirmed(self) -> bool:
        """Whether the driver's commands come from the manual, and nobody has confirmed
        them on this model and firmware. Everything stricter goes by this."""
        return self.row.from_manual and not self.bench_checked

    @property
    def named(self) -> str:
        """An unconfirmed instrument, as the user is told what they'd accept."""
        return (
            f"model {self.row.idn_model} on firmware {self.firmware}. Its commands come"
            " from the manual, and nobody has confirmed them on this model and firmware"
        )

    @property
    def notes(self) -> list[str]:
        """What to tell the user about how this identity was read. The base has none."""
        return []


def status_identity(identity: Identity | None) -> tuple[str | None, str | None]:
    """The identified model and firmware for a status result."""
    if identity is None:
        return None, None
    return identity.row.idn_model, identity.firmware


@dataclass(frozen=True)
class IdentitySequence:
    """Everything a family sends to learn who an instrument is, in order:

    1. what opening the link sends by itself: ``opening``, the text the transport
       reports it by (``opening_clear``), or None for nothing;
    2. ``question``, once, which is ``*IDN?`` but for an instrument behind a network
       adapter or on a serial line whose manual has another one in its place, such as
       ``ID?``. The family's
       catalog has the same as ``common.idn``, and ``identity_fields`` reads the reply.
       For one on a serial line, ``in_words`` is what people read of it in setup's prompt;
       It goes out once more only if the reply raised one of ``again_after``,
       which are replies read to their end, so nothing is left unread, or, with
       ``again_if_silent``, if no whole reply came. Between the two there's only silence,
       so that is for a link whose clear sends nothing (a serial line without a clear
       byte);
       ``remote`` is the catalog entry that puts it in remote, for one that may not answer
       before. It goes out in that silence, but never when Beamfind connects by itself. In
       a stop of one that's known by its cable it may also go out in front of the OFF;
       ``twice`` asks once more at setup alone, also after an answer, and both have to be
       the same: for one that may answer only once after each power-up;
    3. the error list, if ``error_list`` names its catalog entry: ``read_errors``
       asks until it is empty, and yields each error from before as it takes it out,
       so none is lost if a later one can't be read (``ErrorsRemain``).

    Setup's first contact sends it whole (``first_contact``), to an instrument that
    isn't in the bench file yet. An ordinary connection sends the same through the same
    code: the transport's ``open``, ``ask_identity`` (``Driver.identify``) and, in its
    set-up, the family's own read of the error list."""

    opening: str | None = None
    question: str = IDENTITY
    in_words: str = field_of(default="", compare=False)  # it sends nothing
    again_after: tuple[type[ContractViolation], ...] = ()
    again_if_silent: bool = False
    remote: str | None = None
    twice: bool = False
    error_list: str | None = None
    read_errors: Callable[[Callable[[], str]], Iterable[str]] | None = None


def sequence_over(
    sequence: IdentitySequence | None, kind: Kind
) -> IdentitySequence | None:
    """What goes out over this kind of link. Over a network or through a GPIB adapter
    that's the question, once, whatever ``sequence`` has for a driver's other links."""
    if sequence is None or kind not in ("network", *BEHIND_ADAPTER):
        return sequence
    return IdentitySequence(question=sequence.question)


def _asks_once(sequence: IdentitySequence | None) -> bool:
    """Whether its ``question`` goes out once and that's all."""
    return (
        sequence is not None
        and replace(sequence, question=IDENTITY) == IdentitySequence()
    )


class ErrorsRemain(Exception):
    """An error list couldn't be read to its end, though every question was answered.
    Its text says why."""


@dataclass(frozen=True)
class FirstListen:
    """How setup learns that an instrument behind a network adapter is the one its driver
    is for, with no message to it: Beamfind listens once, for up to ``wait_s``, and
    ``knows`` gives what came as text to show the user, or None if it isn't in that
    instrument's own form, of which ``instead`` says why and what to do. ``if_silent`` says
    what the user can do if nothing came. ``until_lf`` is as in ``ReplyContract``."""

    wait_s: float
    knows: Callable[[bytes], str | None]
    instead: Callable[[bytes], str]
    if_silent: str
    until_lf: bool = False


def declared_sequence(cls: type[Driver]) -> IdentitySequence | None:
    """The sequence ``cls`` declares itself, or None: setup identifies through no
    other, since a subclass may reach its instrument another way."""
    return vars(cls).get("identity_sequence")


def ask_identity(
    sequence: IdentitySequence | None,
    ask: Callable[[], str],
    quiet: Callable[[], None] | None = None,
) -> str:
    """The reply to ``*IDN?``, which each ``ask`` sends once, repeated only as
    ``sequence`` declares. A driver that declares none asks once. ``quiet`` is the link's
    clear, for one that asks again if nothing came."""
    again_after = () if sequence is None else sequence.again_after
    try:
        return ask()
    except again_after:
        return ask()
    except AmbiguousIO as first:
        if quiet is None or sequence is None or not sequence.again_if_silent:
            raise
        quiet()
        try:
            return ask()
        except AmbiguousIO as second:
            second.silent = second.silent and first.silent  # of both answers
            raise


def untested_notice(
    *,
    family: str,
    checked: str | None,
    identity: Identity,
    sentence: str,
    model_name: str | None = None,
    instrument: str = "instrument",
    outputs: bool = True,
    turns_on: bool = True,
    untried: str = "",
    unsure: str | None = None,
) -> str:
    """The notice for a unit whose model and firmware the driver wasn't checked with
    on a bench, one frame for every family: ``family`` is the family's label,
    ``checked`` what the driver was checked with (None for nothing yet), then the
    unit's model and firmware, the driver's own ``sentence``, where to report, and what
    holds for one that nobody has confirmed (``FROM_MANUAL``), with ``outputs`` or not, and
    whether Beamfind ever ``turns_on`` one.
    ``model_name`` is for a family whose ``*IDN?`` model field reads badly in the
    sentence (a bare "45"): it names the model in the notice in place of the row's
    ``idn_model``. None, the default, uses ``idn_model``. ``untried`` is how a confirmed
    one is reached, if nobody has tried that (``link_untried``). ``unsure`` is what we
    aren't sure of on one that nobody has confirmed (``Driver.unsure``)."""
    so_far = (
        f"hasn't been confirmed on any {instrument} yet"
        if checked is None
        else f"has been checked only with {checked}"
    )
    model = identity.row.idn_model if model_name is None else model_name
    if identity.unconfirmed:
        if checked is None and unsure:
            so_far = f"hasn't been tried on a real {instrument} yet"
        issues = "github.com/timothybrown/beamfind/issues"
        lines = [f"{UNTESTED} Beamfind's {family} driver {so_far}. {FROM_MANUAL}"]
        if outputs:
            lines += [TURN_OFF_UNTESTED, *([ASKS_EACH_TIME] if turns_on else [])]
        if unsure:
            lines.append(f"We aren't sure yet {unsure}.")
        lines += [
            sentence,
            f"This {instrument} is model {model} on firmware {identity.firmware}.",
            f"If something's off, please tell us at {issues}.",
            "And if you can, please run its bench test, so that we can improve the driver.",
        ]
        return " ".join(lines)
    if untried:
        sentence = f"It's reached {untried}, and nobody has tried it that way. " + (
            f"{TURN_OFF_UNTESTED} {sentence}" if outputs else sentence
        )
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
    - ``stimulus_snapshot(session, unit, since_wall)``: the App's, with the same raw
      token. Note the order: the session comes first here, the unit first in
      ``holds_lease``.
    - ``schedule_background``: the unit's own worker's (``InstrumentWorker``).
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
        tuple[list[tuple[str, str]], list[tuple[str, float, str]]],
    ]
    schedule_background: Callable[..., None]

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
    (the handler never runs), with the caller's session and the arguments as they came,
    and returns a sentence the error ends with, or None: bench_arm's ends the session's
    earlier grant, since the user approved the call in Claude Code's prompt before the
    server saw it (ruling R41), and bench_release's ends the grant it gives up.

    Every tool is one of these, a driver's or built in, so what holds for all of
    them is checked here and nowhere else, its models' schemas included.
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
    on_invalid: Callable[[SessionInfo, dict], str | None] | None = None
    armable: bool = False
    reads: bool = False  # whether ``Kept`` keeps its results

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
                raise ValueError(
                    f"{name}: {field} must be text, not {value!r} (a driver's tool is"
                    " described by its docstring)"
                )
        if not _is_subclass(self.input_model, BaseModel):
            raise TypeError(
                f"{name}: input_model, the args annotation of a driver's tool, must be a"
                f" pydantic BaseModel, not {self.input_model!r}"
            )
        if not _is_subclass(self.output_model, ToolResult):
            raise TypeError(
                f"{name}: output_model, the return annotation of a driver's tool, must"
                f" be a ToolResult subclass, not {self.output_model!r}"
            )
        _check_schemas(name, self.input_model, self.output_model)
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
    effect: Effect
    always_load: bool
    fn: FunctionType
    read_only: bool | None = None
    # None: armable if it energizes (``_spec``); False: an ENERGIZE tool that
    # opts out. Nothing else passes ``check_driver``.
    armable: bool | None = None


@dataclass(frozen=True)
class _Tool:
    """A declared tool with its models resolved, and ``where``, its class and method."""

    where: str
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

    Only what the declaration alone shows is checked here. ``check_driver`` checks
    the rest, by making the tool's ``ToolSpec``.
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
    if effect in MARKED_EFFECTS and is_turn_off(f"_{name}"):
        raise ValueError(
            f"tool {name}: a tool that needs approval can't have a name ending in"
            " off, since the bridge passes a call of that name on however late"
        )
    if read_only is not None and (
        read_only is not False or effect is not Effect.PASSIVE
    ):
        raise ValueError(
            f"tool {name}: read_only may only be False, and only on a PASSIVE tool"
            f" that writes Beamfind's own store, not {read_only!r} on a tool whose"
            f" effect is {effect!r}; otherwise it follows from the effect"
        )

    def declare(fn: F) -> F:
        where = f"tool {name} ({getattr(fn, '__qualname__', repr(fn))})"
        if not isinstance(fn, FunctionType) or not inspect.iscoroutinefunction(fn):
            raise TypeError(f"{where}: @tool goes on an async def method")
        if _MARK in vars(fn):
            raise TypeError(f"{where}: declared twice")
        parameters = _signature(fn).parameters.values()
        if len(parameters) != 3 or any(
            p.kind not in _POSITIONAL or p.default is not p.empty for p in parameters
        ):
            raise TypeError(f"{where}: a tool method takes (self, call, args)")
        declaration = _Declaration(
            name, title, effect, always_load, fn, read_only, armable
        )
        setattr(fn, _MARK, declaration)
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
    ``predicates`` (the live predicates ``live_predicates`` can establish),
    ``limits_model`` (the model for each unit's limits, or None),
    ``instructions_paragraph`` (the family's own rules, which the
    server's instructions join after their instrument-neutral text for a bench with
    a unit on the driver; empty for none), ``direct_sequence_s`` (the deadline of a
    direct command's sequence, its snapshots included), ``simulator``, how the
    instrument is reached, and how a quarantine ends.

    How the instrument is reached:

    - ``reached_by``: the links that lead to the instrument (``transports.open``), the
      usual one first: ``Usbtmc()``, ``Serial()``, ``Vxi11(behind_adapter=True)`` or, for
      a network port of its own, ``Vxi11()``, or behind a GPIB adapter on USB ``Ar488()``
      or ``UsbGpib()``. Each has the family's own transport if its wire isn't the plain
      one. With several, the fields of the entry in the bench file pick one. It opens the
      instrument for the worker, setup and the simulator alike.
      USBTMC finds it by the table's USB IDs and the instrument's ``usb_serial``. A
      serial link goes through a USB-serial cable named by its USB IDs and serial or
      port, at the configured line settings, and needs every cable and line field in
      ``config.SERIAL_FIELDS``. A driver with only that one sets ``line_framing``, has no
      ``vid`` and no row with a ``pid`` (the IDs are the cable's), and uses
      ``StbMode.NONE``. A USBTMC instrument takes none of those fields, and a
      ``current_jack`` only if it's a meter with ``current_jacks``. A network adapter
      answers ``*IDN?`` in the instrument's place (``config.NETWORK_FIELDS``). A driver
      with outputs needs ``over_network`` for one.
    - ``other_ids``: USB IDs that its instruments can have in place of the ``vid`` and a
      row's ``pid``, vendor and product together (``"f4ec:1430"``). Which models have them
      isn't known, so they stand for all;
    - ``named_ids``: USB IDs (``"2a8d:0101"``) that the driver doesn't serve, each with
      what bench_scan says about such a device. Nothing is sent to it.
    - ``option_pair``: for models that ``*IDN?`` doesn't show an option of, the two
      drivers that they can have (``OptionPair``). Both have it.
    - ``over_network``: a class with outputs can turn them off over a network, where a
      stop may have to wait for the bus or the port. A class may say so once it passes
      ``tests/test_behind_adapter.py``, with a rig of its own there. There the worker
      takes for a stop only what comes on the route "safe". So a class whose turn-on sends
      an OFF of its own (``taking_energy_away``) needs that counted first;
    - ``allow_usb_port``: a serial driver can also find the cable by ``usb_port``
      instead of ``usb_serial``. Set ``clear_byte=None`` in the line framing so
      only the identity query goes out on open.
    - ``serial_preview_settings``: a serial driver with limits supplies values
      for ``config.SERIAL_FIELDS`` that it accepts when previewing limits, without the
      USB IDs if its cables have no usual ones. These
      settings are never written to the bench file or used to open a port.
      ``bench_scan`` hints at the family for a cable with their USB IDs.
    - ``line_framing``: a serial family's part of the line settings, which
      ``line_settings_for`` joins to the unit's; None for a USBTMC driver;
    - ``menu_speeds``: for each of the driver's names, the baud rates in the menu of
      the instruments it's for, in the order setup tries them on one approval
      (``other_speeds``). The factory's comes first, and is set at 8N1. Setup sends the
      clear byte at each, so the framing needs one, and prompts, and the transport is a
      ``SerialTransport``. Left out, setup asks at one speed only.
    - ``wiring_keys``: the keys every unit's wiring table must have, exactly; None
      for any keys.
    - ``identity_sequence``: what the family sends to learn who an instrument is
      (``IdentitySequence``). Setup identifies only through a driver that declares its
      own: a subclass doesn't take part with the one it inherits. None, the default,
      asks ``*IDN?`` once on each connection, and setup sends nothing.
    - ``first_listen``: the same for one behind a network adapter (``FirstListen``), which
      must declare it, and no other may.
    - ``no_class_requests``: a sentence saying that a USBTMC instrument gets no clear or
      status-byte read, and why. Every transport to it, setup's too, is then barred from
      them before it opens, and must be a plain ``UsbtmcTransport``. None, the default,
      bars nothing. A scope's class declares it.
    - ``unlisted_ids``: what setup adds about a USBTMC device with this ``vid`` and a
      product ID that no driver lists, for a family whose maker doesn't publish them.

    How a quarantine ends:

    - ``quarantine_exit``: ``"safe"``, when bench_safe verifies every output off
      (a unit with outputs), or ``"reenumeration"``, when the unit, which has none,
      comes back on a reset USB link and passes its identity check and on_connect
      (the worker's quarantine incident). A unit with outputs can't have it;
    - ``reauthorize_on_quarantine``: whether the worker re-authorizes the USB device
      once per quarantine, to reset its link (``"reenumeration"`` only);
    - ``quarantine_next_step``: what the user can do about the quarantine, in place of
      the worker's generic words (``"reenumeration"`` only);
    - ``reopens_after_lost_reply``: after a lost reply nothing goes out, a stop included,
      before the link is opened again and ``*IDN?`` has been answered, whatever the
      firmware. For a driver with outputs that has no recovery of its own;
    - ``absent_next_step``: what the user can check when the instrument doesn't answer,
      in place of the worker's generic words;
    - ``if_it_is_on``: what else can keep it silent on a cable, said beside that it's off.

    ``simulator(unit, state_file, kill_after, stall_after)`` builds the unit's
    simulated device (for a serial driver, the instrument at the cable's far end);
    ``kill_after`` and ``stall_after`` are test-only (Task 14). A builder that also
    takes a keyword ``clock`` gets the App's monotonic clock, so the device keeps the
    App's time. A function assigned to it is stored as a staticmethod.
    """

    model: ClassVar[str]
    aliases: ClassVar[tuple[str, ...]] = ()
    # Which of those names is for each model ``*IDN?`` gives, for bench_scan's note.
    aliases_by_model: ClassVar[Mapping[str, str]] = {}
    other_ids: ClassVar[tuple[str, ...]] = ()
    named_ids: ClassVar[Mapping[str, str]] = {}
    option_pair: ClassVar[OptionPair | None] = None
    models: ClassVar[tuple[ModelRow, ...]]
    # None keeps str.strip()'s original whitespace rules for existing families.
    idn_padding: ClassVar[str | None] = None
    vid: ClassVar[str | None]
    catalog_file: ClassVar[str]
    instrument_label: ClassVar[str] = "instrument"  # in notices and error reports
    suggested_name: ClassVar[str | None] = None  # by setup, in place of that label
    family_label: ClassVar[str]
    checked_text: ClassVar[str | None]
    untested_sentence: ClassVar[str]
    # What we'd like to know from a real one, after "We aren't sure yet": for a driver
    # from the manual alone.
    unsure: ClassVar[str | None] = None
    # Whether only its serial cable and its make and model tell which one it is. Nobody would
    # notice another one in its place, so it's asked at the start of each call. A stop sends
    # its OFF first and asks right after, and goes on until it has read off.
    known_by_its_cable: ClassVar[bool] = False
    # Whether it has no menu for its serial line's settings.
    fixed_line: ClassVar[bool] = False
    stb_mode: ClassVar[StbMode] = StbMode.NONE
    output_bearing: ClassVar[bool] = False
    turns_on: ClassVar[bool] = True  # or only reads its outputs and switches them off
    turn_off_suffix: ClassVar[str] = "output_off"
    local_key: ClassVar[str | None] = None
    # The tools, by their own names, that change something and give readings taken after
    # it or the settings as read back: their results are kept like a PASSIVE tool's
    # (``Kept``).
    sets_and_reads: ClassVar[frozenset[str]] = frozenset()
    # What it is, for a page that draws it.
    kind: ClassVar[str] = "instrument"
    # What its own display is, for a page that draws it (``DISPLAY``): how it lights, what it
    # can draw, which is 7 segments, 14 segments, dots or a picture, and its color.
    display: ClassVar[str] = "lcd screen"
    predicates: ClassVar[frozenset[str]] = frozenset()
    instructions_paragraph: ClassVar[str] = ""
    # The bench sheet for the family, by its file's name in bench-sheets/ without .md.
    bench_sheet: ClassVar[str | None] = None
    # Builder's number: two snapshots of about thirty queries each (the 2230's), the
    # checks and the command fit well within it.
    direct_sequence_s: ClassVar[float] = 30.0
    quarantine_exit: ClassVar[Literal["safe", "reenumeration"]] = "safe"
    reauthorize_on_quarantine: ClassVar[bool] = False
    quarantine_next_step: ClassVar[str | None] = None
    absent_next_step: ClassVar[str | None] = None
    if_it_is_on: ClassVar[str | None] = None
    reopens_after_lost_reply: ClassVar[bool] = False
    limits_model: ClassVar[LimitsModel | None] = None
    reached_by: ClassVar[tuple[Link, ...]] = ()  # every driver names its own
    allow_usb_port: ClassVar[bool] = False
    over_network: ClassVar[bool] = False
    # Whether one behind an adapter is asked who it is at each call, as one with outputs is.
    asked_each_call: ClassVar[bool] = False
    takes_parts: ClassVar[bool] = False  # whether its entry has ``parts``
    on_own_port: bool = False  # whether its entry picks its own network port
    serial_preview_settings: ClassVar[Mapping[str, str | int] | None] = None
    line_framing: ClassVar[LineFraming | None] = None
    menu_speeds: ClassVar[Mapping[str, tuple[int, ...]]] = {}
    wiring_keys: ClassVar[frozenset[str] | None] = None
    identity_sequence: ClassVar[IdentitySequence | None] = None
    first_listen: ClassVar[FirstListen | None] = None
    no_class_requests: ClassVar[str | None] = None
    # Whether no message of an ordinary call may take long to go out over USB either, since a
    # turn-off waits for it. Over a network that's so for each one with outputs.
    short_sends: ClassVar[bool] = False
    # Whether a stop's last resort is some more new connections, and no clear.
    never_cleared: ClassVar[bool] = False
    unlisted_ids: ClassVar[str | None] = None
    simulator: ClassVar[
        Callable[
            [UnitConfig, Path | None, str | None, str | None],
            SimDevice | SimLineDevice | SimGateway,
        ]
        | None
    ] = None

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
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
        kind = kind_of(unit, type(self))
        self.untried = link_untried(type(self), kind)
        self.can_fail = CAN_FAIL.get(kind, ("USB",))
        self.on_own_port = kind == "network"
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
        if any(ids.lower().endswith(f":{wanted}") for ids in cls.other_ids):
            return cls.models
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
    def one_of(cls) -> str:
        """What tells its instruments from other drivers': its name, or its pair's."""
        return cls.option_pair.without if cls.option_pair else cls.model

    @classmethod
    def usb_ids(cls) -> tuple[str, ...]:
        """Each vendor and product ID that its instruments have, together and lower-case,
        as ``f4ec:1430``: the ``vid`` with each of ``pids``, and then ``other_ids``."""
        own = (f"{cls.vid}:{pid}" for pid in cls.pids())
        return tuple(dict.fromkeys(ids.lower() for ids in (*own, *cls.other_ids)))

    @classmethod
    def open_transport(cls, unit: UnitConfig) -> Transport:
        """The transport seam: find the instrument now, over the link that leads to it
        (``reached_by``), and return a transport to it, unopened. No driver overrides
        it or ``transport_to``: one that reaches its instrument another way names a link
        or a transport of its own."""
        return link_of(cls, unit).to_unit(cls, unit)

    @classmethod
    def transport_to(
        cls,
        node: DeviceNode,
        settings: LineSettings | None,
        check: Callable[[], None],
    ) -> Transport:
        """For setup: the transport ``open_transport`` makes, unopened, to a device
        already found, so one that isn't in the bench file is reached the same way.
        ``settings`` is a serial line's, and None for USBTMC. ``check`` raises if the
        port turns out to be another device's: its ``open`` must run it with the port
        open and nothing sent (``checked_open``)."""
        kind = "usbtmc" if settings is None else "serial"
        links = {link.kind: link for link in cls.reached_by}
        return links[kind].to_node(cls, node, settings, check)

    @classmethod
    def line_problem(cls, fields: Mapping[str, Any]) -> str | None:
        """For setup, before it opens a serial port: why the family can't use a cable
        with the USB IDs and line settings in ``fields`` (``SERIAL_FIELDS``), or None.
        A family whose ``validate_unit`` refuses some of them refuses them here too, so
        that nothing is opened for an entry that couldn't be added. No I/O. The
        framework checks the flow control itself (``flow_problem``)."""
        return None

    @classmethod
    def line_settings_for(cls, unit: UnitConfig) -> LineSettings:
        """A serial unit's line settings: the bench file's, with the family's
        framing. ConfigError for a driver that isn't serial, or a unit that leaves
        one out. No I/O."""
        if "serial" not in kinds_of(cls) or cls.line_framing is None:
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
        checks: it leaves the class as it is. The base has none."""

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

    def places_to_note(self) -> list[str]:
        """What a note on its wiring can be about: its channels and outputs, its sockets
        that no stop reaches and the keys that its driver asks for."""
        channels = [*self.unit.limits] or [
            name
            for row in self.models
            for name in getattr(row, "channel_names", tuple)()
        ]
        others = (getattr(self, "switched", ()), self.fixed_outputs(), self.wiring_keys)
        return [*channels, *(name for names in others for name in names or ())]

    def check_notes(self, unit: UnitConfig) -> None:
        """Refuse, with a ConfigError, ``unit``, which is this running instrument's own
        entry with other notes on its wiring (``config.NOTES``)."""
        _check_unit(type(self), unit)
        self.validate_unit(unit)

    def take_notes(self, unit: UnitConfig) -> None:
        """Take those notes. In memory, on any thread, also while it can't be reached."""
        self.unit = unit

    def _check_replacement(self, unit: UnitConfig) -> None:
        """Check that a candidate can be used by this running driver."""
        old = self.unit
        kept = ("name", "driver", "usb_serial", "instrument_serial", "unconfirmed")
        for field in kept:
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

    def unused_outputs(self, snapshot: dict | None) -> Collection[str]:
        """The outputs that aren't there by themselves in the mode that ``snapshot`` has
        read, such as a pair that isn't combined. The base has none."""
        return ()

    def panel_stop(self) -> str:
        """How to stop the instrument without Beamfind, which bench_safe says when it
        couldn't reach it. Empty where the driver has no words for it (the base)."""
        return ""

    def stop_failed(self) -> str:
        """What every stop of this instrument that failed says: bench_safe, then what
        to do at the panel, then the outputs that nothing turns off."""
        panel = self.panel_stop() or "stop at the panel."
        after = f"{TURN_OFF_FALLBACK}. If it can't confirm off: {panel}"
        return " ".join([after, *self.fixed_outputs().values()])

    def stop_asked(self, outputs: list[str]) -> Callable[[list[str]], list[str]]:
        """Over a network, or for one that's known by its cable, ``TimerBook.stop_asked``.
        Else nothing goes on."""
        book = getattr(self, "timer", None)
        goes_on = self.unit.address is not None or self.known_by_its_cable
        return book.stop_asked(outputs) if book and goes_on else lambda left: []

    async def own_stop(
        self,
        call: CallContext,
        names: list[str] | None,
        known: Iterable[str],
        stop: Callable[[SequenceContext, list[str] | None], SafeReport],
        *,
        deadline_s: float,
    ) -> SafeReport:
        """The instrument's own turn-off (``turn_off_suffix``), on bench_safe's route:
        past any lease, while the service drains and after a fault.

        ``names`` are the outputs it was asked to stop, in any letter case; none means
        all of the ``known`` ones. It is accepted once it names one of those, and the
        names the instrument lacks are only noted. Until then nothing is sent and
        nothing changes. An accepted stop makes every earlier call that writes here
        stale (``InstrumentWorker.submit``), ending the covers too, and goes on if its
        caller leaves. It ends no lease and no grant.

        ``stop`` runs on the worker with the outputs named, or None for all of them.
        On an instrument set aside after a fault (``ctx.set_aside``), and once the link
        was lost on the way (``ctx.link_lost``), that is always None. If
        ``ctx.identity_delegated`` is true then, it must clear the link and check the
        identity first."""
        unit = self.unit.name
        by_name = {name.casefold(): name for name in known}
        asked = [name.strip() for name in names or ()]
        named = [by_name[n.casefold()] for n in asked if n.casefold() in by_name]
        named = list(dict.fromkeys(named))
        lacking = list(dict.fromkeys(n for n in asked if n.casefold() not in by_name))
        own = {  # what it has, but doesn't stop by name
            name.casefold(): f"{name} can't be stopped by name. {line}"
            for name, line in (self.fixed_outputs() if lacking else {}).items()
        }
        missing = [
            own.get(name.casefold())
            or f"{name} isn't an output of {unit}, which has only"
            f" {listed(by_name.values())}, so there was nothing to turn off there"
            for name in lacking
        ]

        only = f", not only {listed(named)}" if named else ""
        whole = named or [*by_name.values()]
        over = None  # until it's accepted
        again = False
        connection = 0  # as this stop was asked for; 0 for none yet

        def sequence(ctx: SequenceContext) -> SafeReport:
            restarted = again or ctx.link_lost
            whole = ctx.set_aside or restarted or not named
            report = stop(ctx, None if whole else named)
            if restarted and not ctx.set_aside:
                ctx.note(
                    f"the link to {unit} was down, so this stop started again on a new"
                    f" connection and covered every output{only}. Every grant for it has"
                    " ended"
                )
            if ctx.set_aside:
                ctx.note(
                    f"{unit} was set aside after a fault, so this stop covered every"
                    f" output{only}. Every grant for it has ended"
                )
            elif connection and ctx.unit.generation != connection and not restarted:
                ctx.note(
                    f"this stop reached {unit} on a new connection, so every grant for"
                    " it has ended"
                )
                on = [
                    name
                    for name, live in report.outputs.items()
                    if live == "on" and name not in named
                ]
                if named and on:
                    ctx.note(
                        f"{listed(on)} {'is' if len(on) == 1 else 'are'} still on: you"
                        f" named only {listed(named)}"
                    )

            def link_failed() -> None:
                before = dict(report.outputs)
                stopped_answering(report, ctx)
                if report.outputs != before:
                    report.notes.append(self.stop_failed())

            ctx.if_link_fails(link_failed)
            return report

        async def submit() -> SafeReport:
            return await call.app.workers[unit].submit(
                sequence,
                label=f"{unit}_{self.turn_off_suffix}",
                authority=dataclasses.replace(call.authority, route="safe"),
                writes=True,
                deadline_s=deadline_s,
                priority=Priority.SAFE,
                allow_unhealthy=True,
                overtakes=not again,
            )

        try:
            if lacking and not named:
                what = f"{unit} has no output {listed(lacking)}. It has only"
                what = f"{what} {listed(by_name.values())}."
                raise ToolError(
                    f"Nothing was sent: {own.get(lacking[0].casefold(), what)}",
                    unit=unit,
                    next_step=f"name {listed(by_name.values(), 'or')}, or leave channels"
                    " out to stop them all",
                )
            connection = call.app.workers[unit].state.generation
            over = self.stop_asked(whole)
            with anyio.CancelScope(shield=True):
                try:
                    report = await submit()
                except DeviceGone:
                    # One that restarts, or whose cable goes back in, takes a new
                    # connection. Turning off twice is safe. The first try may have
                    # been stopping every output by then, so this one does.
                    again = True
                    report = await submit()
        except Exception as error:
            raised: Exception = error
            if isinstance(error, OSError):  # one that the server wouldn't show
                raised = ToolError(
                    f"{unit}'s link failed during the turn-off ({described(error)})",
                    unit=unit,
                )
                for note in getattr(error, "__notes__", ()):
                    raised.add_note(note)
            going = over(whole) if over else []
            for line in (*going, *(missing if named else ()), self.stop_failed()):
                raised.add_note(line)
            if raised is error:
                raise
            raise raised from error
        report.notes[:0] = over(
            report.to_go_on_with(whole)
        )  # first, since a long answer is cut
        report.notes.extend(missing)
        try:
            holds, grants = await self._ways_back_on(call)
        except Exception:  # the stop's own report stands
            log.exception("%s: couldn't tell who may turn it on again", unit)
        else:
            if holds or grants:
                report.notes.append(
                    f"{unit} can be turned on again: {listed([*holds, *grants])}."
                    + (" bench_safe ends every grant." if grants else "")
                )
        return report

    async def _ways_back_on(self, call: CallContext) -> tuple[list[str], list[str]]:
        """What an own stop leaves standing: another session's hold on the instrument,
        and then every grant that covers it. It waits only briefly for the leases, whose
        lock can wait on the disk."""
        unit = self.unit.name
        leases = getattr(call.app, "leases", None)
        arming = getattr(call.app, "arming", None)
        session = call.authority.session
        me = None if session is None else public_id(session)
        held: list[dict] | None = []
        if leases is not None:
            held = None
            with anyio.move_on_after(1.0):
                held = await anyio.to_thread.run_sync(
                    leases.snapshot, abandon_on_cancel=True
                )
        holds = [
            f"{lease['label']} ({lease['holder_id']}) holds it"
            for lease in held or ()
            if lease["unit"] == unit and lease["holder_id"] != me
        ]
        if held is None:
            holds.append("another session may hold it, which couldn't be checked")
        grants = []
        for grant in [] if arming is None else arming.snapshot():
            if unit in grant["envelope"]:
                own = grant["session_id"] == me
                whose = f"{grant['label']} ({grant['session_id']})"
                grants.append(f"{'this session' if own else whose} has a grant for it")
        return holds, grants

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

    # Whether ``watch_read`` takes the panel from somebody who is at it, for a moment.
    watch_takes_panel: ClassVar[bool] = False
    # Whether it listens, for a reading that may never come.
    watch_listens: ClassVar[bool] = False

    def watch_read(self, app: App) -> Callable[[SequenceContext], ToolResult] | None:
        """The sequence that reads what a page shows, for somebody who presses "Read now"
        (``read_now.py``), or None if there's nothing to read at the moment. Only Claude
        reads an instrument whose driver has no such method of its own. It changes no
        setting, and leaves what's meant for Claude (``SequenceContext.looking``)."""
        return None

    def to_show(self, result: ToolResult) -> list[Shown]:
        """What one of its results gives for a page to show. No I/O."""
        return result.to_show()

    def read_journal(self, journal: Journal) -> None:
        """Before the workers start: what an earlier run of the service left to put back.
        The base has nothing."""

    def changes_due(self, state: UnitState) -> bool:
        """Whether something that a turn-on changed on the instrument may go back now, by
        what was read last. No I/O. The worker asks behind each item."""
        return False

    def put_changes_back(self, ctx: SequenceContext) -> None:
        """Put it back: the worker's own item, which claims no lease. It reads for itself
        that every output is off, and gives way to a waiting turn-off. What can't go now
        stays due, without an error."""

    def identify(self, ctx: SequenceContext) -> Identity:
        """Check that the instrument is the one the bench file names, from
        ``*IDN?`` (``check_identity``), and return its identity. Nothing is written
        to it before this passes (Design 5.2)."""

        kind = kind_of(self.unit, type(self))
        sequence = sequence_over(self.identity_sequence, kind)

        def quiet() -> None:
            ctx.clear()
            ctx._ambiguous = None  # dealt with, so a later fault is named by its own
            if sequence.remote is not None and ctx.asked_for:
                with ctx.framing():
                    ctx.send(sequence.remote)

        reply = ask_identity(sequence, partial(ctx.query, IDN_ENTRY), quiet)
        return self.check_identity(reply)

    @classmethod
    def identity_question(cls) -> str:
        """What an instrument of this family is asked to learn who it is."""
        return (cls.identity_sequence or IdentitySequence()).question

    @classmethod
    def identity_fields(cls, reply: str) -> list[str]:
        """The reply to ``identity_question`` as maker, model, serial number and firmware,
        each stripped. Any other number of fields names nobody. No I/O.

        A family with a question of its own reads its reply here. It gives another maker's
        fields too, so that a stranger is told from a reply that makes no sense, and
        "none" for a serial number that the reply doesn't have. The firmware is at most 40
        printable characters with no comma in them, so it can be shown and confirmed."""
        return [field.strip(cls.idn_padding) for field in reply.split(",")]

    def check_identity(self, reply: str) -> Identity:
        """The identity an ``*IDN?`` reply names, if it is this unit's: four fields,
        each stripped; a row of the table for its maker (case-insensitively) and
        model; the bench file's serial; firmware ``parse_firmware`` can read, any
        version; and no ``row_problem``. Otherwise ToolError, naming every field
        that failed. The worker checks every ``*IDN?`` reply on a connection with
        it, so it does no I/O. Behind a network adapter the reply is the adapter's
        (``_behind_adapter``)."""
        if self.first_listen is not None:  # it can't be asked itself
            return _behind_adapter(self, reply)
        expected = self.unit.instrument_serial
        behind_adapter = self.unit.link is not None  # which has been checked
        own_port = self.unit.address is not None and not behind_adapter

        def serial_problem(serial: str) -> str | None:
            if own_port and only_zeros(serial):
                return f"serial {serial!r}. {ONLY_ZEROS}"
            if behind_adapter or serial == expected:
                return None
            return f"serial: expected {expected!r}, found {serial!r}"

        identity = _identity_in(
            self, reply, self.unit.name, serial_problem, self.row_problem
        )
        networked = self.unit.address or self.unit.link  # where anybody could answer
        if networked and shown_name(identity.firmware) != identity.firmware:
            raise ToolError(
                f"{self.unit.name}'s {self.identity_question()} gives a firmware that"
                f" Beamfind can't show: {identity.firmware[:SHOWN_NAME]!r}",
                unit=self.unit.name,
                command=self.identity_question(),
                next_step=IDENTITY_NEXT_STEP,
            )
        return identity

    @classmethod
    def found_identity(cls, reply: str) -> Identity:
        """The identity an ``*IDN?`` reply names when no bench file entry says whose
        it should be: ``check_identity``'s checks, without the entry's. ``serial`` is
        what an entry's ``instrument_serial`` must say for ``check_identity`` to accept
        the same reply. No I/O. A family whose ``check_identity`` reads the reply its
        own way overrides both."""

        def serial_problem(serial: str) -> str | None:
            if IDN_FIELD.fullmatch(serial):
                return None
            return f"serial: the bench file can't hold {serial!r}"

        return _identity_in(cls, reply, None, serial_problem, lambda row: None)

    @classmethod
    def parse_firmware(cls, field: str) -> str | None:
        """The firmware version in ``*IDN?``'s fourth field, as ``bench_checked``
        lists it, or None if the field doesn't read as one, which refuses the
        identity. The base: the field, stripped; None if that's empty. A classmethod,
        so it runs on the driver class with no instance, and reads only class
        attributes."""
        return field.strip() or None

    @classmethod
    def unlisted(cls, maker: str, model: str, reply: str) -> str:
        """Why no row fits ``*IDN?``'s ``reply``: the model under another maker, or not
        listed at all. A family may say more. What it takes from ``reply`` mustn't have
        the serial number in it. A classmethod, as ``parse_firmware`` is."""
        makers = sorted({row.idn_maker for row in cls.models if row.idn_model == model})
        if makers:
            expected = " or ".join(repr(known) for known in makers)
            return f"maker: expected {expected} for model {model!r}, found {maker!r}"
        return f"model {model!r} isn't one this driver lists"

    def row_problem(self, row: ModelRow) -> str | None:
        """Why this unit can't be the row's model, such as a channel layout the bench
        file doesn't give it, or None. Its text joins the identity's refusal. The
        base finds none."""
        return None

    def limits_misfit(self, row: ModelRow) -> str | None:
        """Why a new entry's limits don't fit this model, for a driver that knows its
        ratings only once the instrument has said who it is, or None. For setup, on a
        driver of its own. A connection takes such limits, and no turn-on does."""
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
        return cls._untested_notice(identity)

    def untried_notice(self, identity: Identity) -> str:
        """The same notice for a confirmed model on a link that nobody has tried."""
        return self._untested_notice(identity, self.untried)

    @classmethod
    def _untested_notice(cls, identity: Identity, untried: str = "") -> str:
        return untested_notice(
            family=cls.family_label,
            checked=cls.checked_text,
            identity=identity,
            sentence=cls.untested_sentence,
            instrument=cls.instrument_label,
            outputs=cls.output_bearing,
            turns_on=cls.turns_on,
            untried=untried,
            unsure=cls.unsure,
        )

    def connection_notes(self, identity: Identity) -> list[str]:
        """Notes for the first result delivered on each connection, after the
        untested notice, once the connection's first identity is accepted. No I/O.
        The base has none."""
        return []

    def observe_reply(self, ctx: SequenceContext, entry_id: str, reply: str) -> None:
        """Observe a successful catalog query, including direct queries. ``ctx.asked`` has
        its arguments. No I/O."""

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

    def around_direct(
        self, ctx: SequenceContext, parsed: ParsedCommand
    ) -> AbstractContextManager[None]:
        """What the direct set form is sent in, right after ``before_direct``: for a note
        that has to stand once the command went, however the call goes on. The base adds
        nothing."""
        return nullcontext()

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
        """What of the driver's own keeps a restart waiting, from memory alone: its health,
        unless it's only absent, and its service timer, but no stop of one that's as good as
        switched off and had nothing on. The outputs that Beamfind turned on
        are the daemon's to name (``UnitState.own_on``)."""
        timer = getattr(self, "timer", None)
        stops = bool(not state.gone or state.maybe_on or state.left_on)
        reasons = [] if timer is None else timer.busy_reasons(stops=stops)
        if state.health in (Health.OK, Health.ABSENT):
            return reasons
        return [f"health {state.health}", *reasons]

    def driven_with(self, output: str) -> Collection[str]:
        """This output, and any other name that it goes by."""
        return [output]

    def outputs_not_off(self, ctx: SequenceContext) -> list[str]:
        """Each output not read off on a fresh read, one line naming it and why:
        what removing the unit from the bench file needs to be empty. An output
        whose state can't be read counts as not off; a read that fails raises. It
        only reads, as ``snapshot`` does. The base reads nothing: with no outputs it
        gives none, and for an output-bearing driver one line saying its outputs
        can't be read off, so none ever counts as off. **Store what was read as the
        unit's snapshot,** as ``snapshot`` does: bench_file_edit goes by it to tell an
        output that reads on, whose unit it never removes, from one that reads unknown,
        whose unit goes if the user approves it."""
        if not self.output_bearing:
            return []
        return [f"{self.model}'s driver can't read its outputs off"]

    def idle_read(self) -> Callable[[SequenceContext], dict | None] | None:
        """The sequence that reads the outputs afresh for the check before a restart,
        so that one turned on at the panel since the last read is seen. The service
        runs it on a unit in good health that nobody holds. It returns the unit's
        stored snapshot, or None if it didn't read, such as with a turn-off waiting."""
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
        return [_spec(found, unit_name, self) for found in _tools(type(self))]


class NotAName(ToolError):
    """An answer to who it is that isn't one, such as an old reading. It says nothing of the
    model, so setup doesn't suggest asking for its support."""


ONLY_ZEROS = (
    "It gives only zeros for its serial number, so on a network Beamfind couldn't tell it"
    " from another one that has its address later. Connect it by USB, if its driver can"
)


def only_zeros(serial: str) -> bool:
    return not serial.strip("0")


def known_by_cable(cls: type[Driver], serial: str) -> bool:
    """Whether only its cable tells an instrument from another of its kind, since its serial
    number is nothing but zeros, as every HP 34401A's is. Never for one with outputs: its
    timers, its limits and the journal go by the serial number."""
    has_outputs = cls.output_bearing or cls.limits_model is not None
    return not has_outputs and only_zeros(serial)


def fields_in(driver: Driver | type[Driver], reply: str) -> list[str]:
    """``identity_fields``, or none if the family's reading of ``reply`` fails or isn't four
    texts: what can't be read names nobody."""
    try:
        fields = driver.identity_fields(reply)
    except Exception:
        log.exception("%s couldn't read the identity %r", driver.model, reply)
        return []
    if not (isinstance(fields, list) and all(isinstance(f, str) for f in fields)):
        log.error("%s read the identity %r as %r", driver.model, reply, fields)
        return []
    return fields


def not_this_unit(unit: str) -> str:
    """How the refusal of an identity that isn't ``unit``'s begins."""
    return f"{unit} isn't the instrument the bench file names"


def _identity_in(
    driver: Driver | type[Driver],
    reply: str,
    unit: str | None,
    serial_problem: Callable[[str], str | None],
    row_problem: Callable[[ModelRow], str | None],
) -> Identity:
    """``check_identity`` on a driver for its ``unit``, or ``found_identity`` on a
    class, with None. A driver may read a field or find a row its own way, on the
    instance or the class, so each is asked of ``driver``."""
    next_step = None if unit is None else IDENTITY_NEXT_STEP
    fields, question = fields_in(driver, reply), driver.identity_question()
    if len(fields) != 4:
        raise ToolError(
            f"{unit or 'the instrument'}'s {question} read {reply!r}, "
            + (
                "not the four fields maker, model, serial and firmware"
                if question == IDENTITY
                else f"which isn't how a {driver.family_label} answers it"
            ),
            unit=unit,
            command=question,
            next_step=next_step
            and f"{next_step}. One that was just switched on may still be starting up:"
            " wait, then try again",
        )
    maker, model, serial, field = fields
    wrong = []
    row = driver.row_for(maker, model)
    if row is None:
        wrong.append(driver.unlisted(maker, model, reply))
    problem = serial_problem(serial)
    if problem is not None:
        wrong.append(problem)
    firmware = driver.parse_firmware(field)
    if not firmware:
        wrong.append(f"firmware: {field!r} doesn't read as a firmware version")
    problem = None if row is None else row_problem(row)
    if problem is not None:
        wrong.append(problem)
    if wrong:
        what = (
            f"the {driver.family_label} driver can't use this instrument"
            if unit is None
            else not_this_unit(unit)
        )
        raise ToolError(
            f"{what}: {'; '.join(wrong)}",
            unit=unit,
            command=question,
            next_step=next_step,
        )
    return Identity(row, serial, firmware)


# What stands for the firmware of an instrument that only its adapter answers for.
NOT_REPORTED = "not reported"


def _behind_adapter(driver: Driver, reply: str) -> Identity:
    """The identity of an instrument that can't be asked: the driver's one model, if
    ``reply`` is from the adapter that the bench file names (``check_adapter``).
    ``serial`` is that adapter's."""
    serial = check_adapter(driver.unit, reply)
    return Identity(driver.models[0], serial, NOT_REPORTED)


def check_adapter(unit: UnitConfig, reply: str) -> str:
    """The serial number in ``reply``, an adapter's to ``*IDN?``, if it's the one that the
    bench file names. Otherwise ToolError."""
    fields = [field.strip() for field in reply.split(",")]
    if len(fields) == 4 and fields[2] == unit.gateway_serial:
        return fields[2]
    raise ToolError(
        f"the adapter at {unit.address} isn't the one the bench file names for"
        f" {unit.name}: its *IDN? read {reply!r}, and the third of its four fields must be"
        f" gateway_serial, {unit.gateway_serial!r}. Nothing was asked of {unit.link}",
        unit=unit.name,
        command="*IDN?",
        next_step="have the user check the adapter's address, and gateway_serial in the"
        " bench file",
    )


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
    found_tools = _tools(cls)
    for found in found_tools:
        try:
            _spec(found, "instrument", None)
        except (TypeError, ValueError) as e:
            raise TypeError(f"{found.where}: {e}") from e
    stops = [
        found.declaration
        for found in found_tools
        if found.declaration.name == cls.turn_off_suffix
        and found.declaration.effect is Effect.CONFIGURE
    ]
    if any(
        "own_stop" not in inspect.unwrap(stop.fn).__code__.co_names for stop in stops
    ):
        raise TypeError(
            f"{cls.__qualname__}'s turn-off, {cls.turn_off_suffix!r}, must call"
            " self.own_stop itself: without it an earlier turn-on could still run"
            " after the stop"
        )
    if cls.output_bearing and not stops:
        raise TypeError(
            f"{cls.__qualname__} is output-bearing, so it must declare its own"
            f" turn-off, a CONFIGURE tool named {cls.turn_off_suffix!r}"
            " (turn_off_suffix): it never asks, and nothing refuses it"
        )


def _check_framework(cls: type[Driver]) -> None:
    """The framework's own rules: attributes, hooks, and what a local key or outputs
    require."""
    name = cls.__qualname__
    _check_attributes(cls, name)
    check_kept(
        cls,
        Driver,
        _FRAMEWORK,
        "which drivers don't: tools are declared with @tool, writes are framed by"
        " begin_write and end_write, a turn-off tool runs own_stop, and identity_sequence"
        " has the identity question",
    )
    if missing := sorted(getattr(cls, "__abstractmethods__", ())):
        raise TypeError(f"{name} must implement {', '.join(missing)}")
    check_hooks(cls, Driver, _HOOKS)
    _check_transport(cls, name)
    _check_identity_sequence(cls, name)
    _check_from_manual(cls, name)
    if cls.local_key is not None and inherits(cls, Driver, "hand_back"):
        raise TypeError(
            f"{name} has a local_key ({cls.local_key!r}), so it has a remote mode to"
            " leave: it must implement hand_back"
        )
    if cls.output_bearing:
        missing = [hook for hook in _OUTPUT_HOOKS if inherits(cls, Driver, hook)]
        if missing:
            raise TypeError(
                f"{name} is output-bearing, so it must implement {', '.join(missing)}:"
                " the base versions would read as nothing on, no errors and nothing"
                " to frame"
            )
        if not inherits(cls, Driver, "before_write"):
            raise TypeError(
                f"{name} is output-bearing, so it keeps the base before_write: the"
                " hook runs before every write, a turn-off's included, and must"
                " never refuse one or do I/O"
            )
    if cls.limits_model is not None:
        missing = [hook for hook in _LIMITS_HOOKS if inherits(cls, Driver, hook)]
        if missing:
            raise TypeError(
                f"{name} has a limits_model, so it must implement {', '.join(missing)}:"
                " only the driver knows its channels' ratings"
            )


def _check_transport(cls: type[Driver], name: str) -> None:
    """How the instrument is reached, which only ``reached_by`` says. Each link has rules of
    its own, and a driver with several keeps them all. For a serial link it has a framing
    and no status byte (RS-232 has none). USB IDs belong to USBTMC, since a cable's are in
    the entry. For a network link see ``_check_network_links``."""
    for opener in ("open_transport", "transport_to"):
        if not inherits(cls, Driver, opener):
            raise TypeError(
                f"{name} has its own {opener}, and Beamfind opens every instrument"
                " itself. For replies that need their own handling, name your transport"
                " in the link: reached_by = (Usbtmc(MyTransport),). For another way to"
                " find the instrument, name a link of your own, derived from Usbtmc or"
                " Serial"
            )
    kinds = kinds_of(cls)
    if len(set(kinds)) != len(kinds):
        raise TypeError(f"{name}.reached_by has two links of one kind: {kinds}")
    for link in cls.reached_by:
        if isinstance(link, Vxi11 | Ar488 | UsbGpib):
            continue
        by_usb = isinstance(link, Usbtmc)
        if issubclass(link.transport, UsbtmcTransport) is not by_usb:
            raise TypeError(
                f"{name}.reached_by has {link.transport.__name__} on the wrong link: it's"
                f" for {'a serial line' if by_usb else 'USBTMC'}"
            )
        if (
            by_usb
            and cls.no_class_requests is not None
            and link.transport is not UsbtmcTransport
        ):
            raise TypeError(
                f"{name} has no_class_requests, so it must name plain Usbtmc(): Beamfind"
                f" can't keep class requests from {link.transport.__name__}"
            )
    by_usb = "usbtmc" in kinds  # too, so its USB IDs are its own
    if {"network", *BEHIND_ADAPTER} & {*kinds}:
        _check_network_links(cls, name, kinds)
        if not by_usb and "serial" not in kinds:
            return
    if "adapter" not in kinds and cls.first_listen is not None:
        raise TypeError(f"{name}.first_listen is for one behind a network adapter")
    if "serial" not in kinds:
        if cls.allow_usb_port:
            raise TypeError(f"{name}.allow_usb_port requires a serial driver")
        if cls.line_framing is not None:
            raise TypeError(
                f"{name} reaches its instrument by USBTMC, so its line_framing must"
                " be None"
            )
        return
    problems = []
    if cls.line_framing is None:
        problems.append("set line_framing")
    elif not cls.line_framing.prompts and any(
        isinstance(link, Serial) and link.transport is SerialTransport
        for link in cls.reached_by
    ):
        problems.append(
            "name Serial(LineTransport): plain Serial() needs a prompt after each line"
        )
    elif cls.allow_usb_port and cls.line_framing.clear_byte is not None:
        problems.append(
            "set clear_byte=None so only *IDN? is sent before identification"
        )
    if cls.vid is not None and not by_usb:
        problems.append(
            f"have vid None, not {cls.vid!r}: the cable's IDs are the instrument's"
        )
    pids = [row.pid for row in cls.models if row.pid is not None]
    if pids and not by_usb:
        problems.append(
            f"have no row with a pid ({', '.join(pids)}): the cable's IDs are the"
            " instrument's"
        )
    if cls.stb_mode is not StbMode.NONE:
        problems.append(
            f"use StbMode.NONE, not {cls.stb_mode!r}: RS-232 has no status byte"
        )
    if cls.no_class_requests is not None and not by_usb:
        problems.append("leave no_class_requests None: RS-232 has no class requests")
    if problems:
        raise TypeError(f"{name} is a serial driver, so it must {'; '.join(problems)}")


def _check_network_links(cls: type[Driver], name: str, kinds: tuple[Kind, ...]) -> None:
    """What a network link asks of its driver: neither a status byte nor what belongs to
    another link that it doesn't have. Behind an adapter it may be one that can't say who
    it is. Then it has no other link, no outputs and one model, which nothing but the
    bench file names."""
    where = "behind a network adapter"
    if "network" in kinds:
        where = "on a network port of its own"
    # One that answers *IDN? is asked once on each connection, and says its model. Beside
    # another link the rest of its sequence is for that, and it may be inherited, as there.
    if {"usbtmc", "serial"} & {*kinds}:
        asked = cls.identity_sequence is not None
    else:
        sequence = declared_sequence(cls)
        asked = sequence is not None and sequence == sequence_over(sequence, "network")
    if {"ar488", "usbgpib"} & {*kinds} and (
        cls.output_bearing or cls.limits_model is not None
    ):
        raise TypeError(
            f"{name} has outputs, so for now it can't be behind an AR488 or a UsbGpib: a"
            " stop would wait until a read is over, and a message that broke off could"
            " spoil it"
        )
    if not asked and kinds != ("adapter",):
        raise TypeError(
            f"{name} is {where}, so it must declare identity_sequence ="
            " IdentitySequence(): *IDN? once"
        )
    if cls.output_bearing or cls.limits_model is not None:
        if not asked:
            raise TypeError(
                f"{name} has outputs and can't say who it is, so for now it can't be"
                " behind a network adapter"
            )
        if not cls.over_network:
            raise TypeError(
                f"{name} has outputs, and its class doesn't say over_network: nobody"
                " has shown that it can turn them off over a network"
            )
    unset = [] if "usbtmc" in kinds else ["vid", "no_class_requests"]
    unset += [] if "serial" in kinds else ["line_framing"]
    unset += [] if asked else ["identity_sequence"]
    given = [each for each in unset if getattr(cls, each) is not None]
    several = len(cls.models) != 1 and not asked
    if given or several or cls.stb_mode is not StbMode.NONE:
        raise TypeError(
            f"{name} is {where}, so it must have"
            f"{'' if asked else ' one model,'} StbMode.NONE and None for"
            f" {', '.join(unset) or 'nothing else'}"
        )
    listens = isinstance(vars(cls).get("first_listen"), FirstListen)
    if listens is asked or (asked and cls.first_listen is not None):
        raise TypeError(
            f"{name} is behind a network adapter, so it must declare first_listen if"
            " it can't say who it is, since setup needs a reply in its own form, or"
            " identity_sequence = IdentitySequence() if it answers *IDN?, not both"
        )


def _check_identity_sequence(cls: type[Driver], name: str) -> None:
    """What a driver that declares its own ``identity_sequence`` must be, so that setup
    reaches and reads an instrument as a connection does, and sends what is declared.
    A driver that declares none may use the names of setup's hooks for its own."""
    sequence = declared_sequence(cls)
    if sequence is None:
        if cls.identity_question() != IDENTITY:  # with another driver's sequence
            raise TypeError(
                f"{name} would ask {cls.identity_question()} by a sequence that it only"
                " inherits: declare its own identity_sequence"
            )
        return
    check_hooks(cls, Driver, ("found_identity", "identity_fields", "line_problem"))
    problems = []
    if cls.line_framing is not None:
        byte = cls.line_framing.clear_byte
        sent = None if byte is None else _clear_name(byte)
        if sequence.opening != sent:
            problems.append(f"declare opening={sent!r}, what its line_framing sends")
        if cls.menu_speeds and (byte is None or not cls.line_framing.prompts):
            problems.append("give menu_speeds only with a clear_byte and prompts")
    if sequence.again_if_silent and (  # which counts there only, also beside a network
        "serial" not in kinds_of(cls)
        or "usbtmc" in kinds_of(cls)
        or cls.line_framing is None
        or cls.line_framing.clear_byte is not None
    ):
        problems.append(
            "give again_if_silent only over a serial line with no clear_byte, where"
            " nothing but silence comes between the two questions"
        )
    if sequence.remote is not None and not sequence.again_if_silent:
        problems.append("give remote only with again_if_silent")
    behind = {*kinds_of(cls)} <= BEHIND_ADAPTER
    if sequence.question != IDENTITY and not behind and kinds_of(cls) != ("serial",):
        problems.append(
            f"ask {IDENTITY}, not {sequence.question!r}: only an instrument behind a"
            " network adapter, an AR488 or a UsbGpib, or on a serial line, may have"
            " another question"
        )
    if cls.stb_mode is not StbMode.NONE:
        problems.append("use StbMode.NONE: a sequence has no status-byte request")
    hooks = {"check_identity", "found_identity"}
    if next(own for c in cls.__mro__ if (own := vars(c).keys() & hooks)) == {
        "check_identity"
    }:
        problems.append("override found_identity with check_identity")
    if problems:
        raise TypeError(
            f"{name} declares an identity_sequence, so it must {'; '.join(problems)}"
        )


def _check_from_manual(cls: type[Driver], name: str) -> None:
    """What a driver with a model from its manual must declare, so that no more goes to
    one than the manual gives, and as little as possible while nobody is there."""
    rows = [row for row in cls.models if row.from_manual]
    if not rows:
        return
    problems = []
    # Setup can't ask over a network, and a connection there sends *IDN? alone.
    networked = cls.first_listen is not None
    sequence, silent = declared_sequence(cls), IdentitySequence(again_if_silent=True)
    asks = None if sequence is None else replace(sequence, remote=None)
    alone = _asks_once(asks) or asks in (silent, replace(silent, twice=True))
    if not networked and not alone:
        problems.append("declare identity_sequence = IdentitySequence(): *IDN? alone")
    others = {getattr(row, "profile", None) for row in cls.models if row not in rows}
    for row in rows:
        profile = getattr(row, "profile", "")
        if not PROFILE_NAME.fullmatch(str(profile)):
            problems.append(
                f"give {row.idn_model} a profile, by which the catalog cites the manual"
            )
        elif profile in others:  # whose records would count for this one
            problems.append(
                f"give {row.idn_model} another profile than {profile}, which a model"
                " that isn't from its manual has"
            )
    if "usbtmc" in kinds_of(cls) and cls.no_class_requests is None:
        problems.append("declare no_class_requests, and say why")
    if cls.reauthorize_on_quarantine:
        problems.append("leave reauthorize_on_quarantine False")
    if cls.output_bearing and inherits(cls, Driver, "idle_read"):
        problems.append("implement idle_read, which is all that start-up asks of it")
    if problems:
        raise TypeError(
            f"{name} has a model from its manual, so it must {'; '.join(problems)}"
        )


def flow_problem(cls: type[Driver], flow_control: str | None) -> str | None:
    """Why the serial family ``cls`` can't use this flow control, or None."""
    assert cls.line_framing is not None
    supported = cls.line_framing.flow_controls
    if flow_control in supported:
        return None
    return (
        f"the {cls.model} driver supports flow_control"
        f" {', '.join(map(repr, sorted(supported)))}, not {flow_control!r}"
    )


def _check_unit(cls: type[Driver], unit: UnitConfig) -> None:
    """The framework's rules for a unit on ``cls``, which no driver overrides: the
    cable and line fields its transport needs and no others, and the wiring keys
    the driver declares. ConfigError naming each field."""
    where = f"{cls.instrument_label} {unit.name}"
    try:
        picked = kind_of(unit, cls)
    except ConfigError as error:
        raise ConfigError(f"{where}: {error}") from None
    if picked in ("network", *BEHIND_ADAPTER):
        _check_network_unit(cls, unit, where, ENTRY_KINDS[picked])
        if picked == "ar488":
            _check_board(unit, where)
        if picked == "usbgpib":
            _check_usbgpib(unit, where)
    elif cls.allow_usb_port and picked == "serial":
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
    kind = ENTRY_KINDS[picked]
    given = [name for name in OPTIONAL_FIELDS if getattr(unit, name) is not None]
    if picked == "serial":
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
        if problem := flow_problem(cls, unit.flow_control):
            raise ConfigError(f"{where}: {problem}")
        if extra := kind.not_its(given):
            raise ConfigError(
                f"{where}: the {cls.model} driver reaches its instrument {kind.how}, so"
                f" the bench file can't give {', '.join(extra)}"
            )
    elif picked == "usbtmc" and (
        given := [
            name
            for name in given
            if name != "current_jack" or not getattr(cls, "current_jacks", None)
        ]
    ):
        raise ConfigError(
            f"{where}: the {cls.model} driver reaches its instrument by USBTMC, so"
            f" the bench file can't give {', '.join(given)}"
        )
    elif picked == "usbtmc" and not unit.usb_serial.strip():
        raise ConfigError(f"{where}: usb_serial can't be blank")
    if unit.parts and not cls.takes_parts:
        raise ConfigError(f"{where}: only a relay switch's entry has parts")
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


def _check_network_unit(
    cls: type[Driver], unit: UnitConfig, where: str, kind: EntryKind
) -> None:
    how = f"{where}: the {cls.model} driver reaches its instrument {kind.how}"
    if missing := [name for name in kind.needs if not getattr(unit, name)]:
        raise ConfigError(
            f"{how}, so the bench file must give {listed(kind.needs)}; it"
            f" leaves out {', '.join(missing)}"
        )
    given = kind.not_its(unit.model_fields_set)
    if unit.current_jack is not None and not getattr(cls, "current_jacks", None):
        given.append("current_jack")
    if given := sorted({*given}):
        raise ConfigError(f"{how}, so the bench file can't give {', '.join(given)}")


def _check_board(unit: UnitConfig, where: str) -> None:
    """An AR488's entry names its board in one way, and an address that it can call."""
    if bool(unit.usb_serial.strip()) == bool(unit.usb_port):
        raise ConfigError(
            f"{where}: give either a non-blank usb_serial or usb_port for the AR488"
        )
    if not AR488_LINK.fullmatch(unit.link or ""):
        raise ConfigError(f"{where}: {AR488_LINK_IS}, not {unit.link!r}")


def _check_usbgpib(unit: UnitConfig, where: str) -> None:
    """A UsbGpib's USB serial number, with its AutoID off, has the address that link has."""
    link = usbgpib_link(unit.usb_serial)
    if link is None:
        raise ConfigError(
            f"{where}: usb_serial isn't a UsbGpib's with its AutoID off, which is GPIB_, two"
            f" digits, _ and 20 more characters, not {unit.usb_serial!r}"
        )
    if unit.link != link:
        raise ConfigError(
            f"{where}: usb_serial says that its instrument is at {link}, and link says"
            f" {unit.link}"
        )


# The equipment classes (``equipment_class``), such as DigitalScope.
_EQUIPMENT_CLASSES: set[type] = set()


def equipment_class[T: type](cls: T) -> T:
    """Mark ``cls`` as an equipment class: a Driver subclass that names no model and
    that families subclass, such as DigitalScope. Its ``check_class`` is the
    framework's, run after every family's (``_check_layers``)."""
    if not (inspect.isclass(cls) and issubclass(cls, Driver)) or "model" in vars(cls):
        raise TypeError(f"{cls!r} isn't a Driver subclass that names no model")
    _EQUIPMENT_CLASSES.add(cls)
    return cls


def equipment_type(cls: type[Driver]) -> type[Driver]:
    """The nearest equipment class that ``cls`` is a family of. Where a class has types
    of its own, a type may change what the class does, and a family keeps the type's."""
    return next(c for c in cls.__mro__ if c in _EQUIPMENT_CLASSES)


def _check_layers(cls: type[Driver]) -> None:
    """Each layer's own rules: the ``check_class`` each class in the driver's
    ancestry defines itself, so whatever a subclass defines, every layer's run.

    Each is checked before any runs, one a subclass shadows included: a classmethod
    whose function returns plainly, since an async or generator one would never run
    its body. The families' run first, the base-most family first; then the
    framework's layers (Driver's and each equipment class's), so an equipment
    class's rules have the last word."""
    layers = []
    for klass in reversed(cls.__mro__):
        own = vars(klass).get("check_class")
        if own is None:
            continue
        function = own.__func__ if isinstance(own, classmethod) else None
        if not _returns_plainly(function):
            raise TypeError(
                f"{klass.__qualname__}.check_class must be a classmethod that"
                f" returns plainly (not async, not a generator), not {own!r}"
            )
        layers.append((klass is Driver or klass in _EQUIPMENT_CLASSES, klass, function))
    for framework in (False, True):
        for is_framework, layer, function in layers:
            if is_framework is framework:
                function(cls)


# Driver's own methods, which a driver doesn't override: tools come only from @tool
# declarations, every write sequence is framed the one way, and only identity_sequence
# says what an instrument is asked before it's known.
_FRAMEWORK = ("own_stop", "tool_specs", "write_sequence", "identity_question")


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
        and type(row.from_manual) is bool
    )


def _usb_ids(value: str) -> bool:
    halves = value.split(":")
    return len(halves) == 2 and all(map(USB_ID.fullmatch, halves))


def _sequence(value: IdentitySequence) -> bool:
    return (
        (value.opening is None or _words(value.opening))
        and isinstance(value.again_after, tuple)
        and all(_is_subclass(e, ContractViolation) for e in value.again_after)
        and (
            value.error_list is value.read_errors is None
            or (_words(value.error_list) and callable(value.read_errors))
        )
    )


_IDN_FIELD = "an *IDN? field: text, with no commas or surrounding spaces"
DISPLAY = re.compile(
    "(led|lcd|vfd|crt) (screen|(numeric|alpha|matrix|screen)"
    " (red|green|amber|blue|white|grey))"
)
_ATTRIBUTES: dict[str, tuple[str, Callable[[Any], bool]]] = {
    "display": (
        (
            "led, lcd, vfd or crt, then numeric, alpha, matrix or screen, then red,"
            " green, amber, blue, white or grey, which only a screen may leave out"
        ),
        lambda v: isinstance(v, str) and DISPLAY.fullmatch(v) is not None,
    ),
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
            f" bench_checked a frozenset, each {_IDN_FIELD}, and from_manual True or"
            " False"
        ),
        lambda v: isinstance(v, tuple) and bool(v) and all(map(_model_row, v)),
    ),
    "vid": (
        "four hex digits, or None when no row has a pid",
        lambda v: v is None or (isinstance(v, str) and USB_ID.fullmatch(v) is not None),
    ),
    "other_ids": (
        "a tuple of USB IDs, vendor and product, such as 'f4ec:1430'",
        lambda v: (
            isinstance(v, tuple)
            and all(isinstance(ids, str) and _usb_ids(ids) for ids in v)
        ),
    ),
    "option_pair": (
        "an OptionPair or None",
        lambda v: v is None or isinstance(v, OptionPair),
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
    "turn_off_suffix": (
        (
            '"off" or a name ending in "_off": the bridge knows a turn-off by that, and'
            " passes it on however late"
        ),
        lambda v: isinstance(v, str) and is_turn_off(f"_{v}"),
    ),
    "local_key": (
        "None or non-empty text",
        lambda v: v is None or (isinstance(v, str) and bool(v.strip())),
    ),
    "predicates": (
        "a frozenset of predicate names",
        lambda v: isinstance(v, frozenset) and all(isinstance(p, str) and p for p in v),
    ),
    "instructions_paragraph": (
        "text: the family's paragraph in the server's instructions, or empty",
        lambda v: isinstance(v, str),
    ),
    "bench_sheet": (
        "None or the name of a file in bench-sheets, without .md",
        lambda v: v is None or (isinstance(v, str) and bool(SHEET_NAME.fullmatch(v))),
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
    "absent_next_step": (
        "None or non-empty text",
        lambda v: v is None or _words(v),
    ),
    "if_it_is_on": ("None or non-empty text", lambda v: v is None or _words(v)),
    "reopens_after_lost_reply": ("True or False", lambda v: type(v) is bool),
    "limits_model": (
        "None or a LimitsModel",
        lambda v: v is None or isinstance(v, LimitsModel),
    ),
    "reached_by": (
        (
            "a tuple of links of beamfind.transports.open: say in it which link leads to"
            " the instrument, such as reached_by = (Usbtmc(),)"
        ),
        lambda v: (
            type(v) is tuple and bool(v) and all(isinstance(each, Link) for each in v)
        ),
    ),
    "allow_usb_port": ("True or False", lambda v: type(v) is bool),
    "fixed_line": ("True or False", lambda v: type(v) is bool),
    "over_network": ("True or False", lambda v: type(v) is bool),
    "asked_each_call": ("True or False", lambda v: type(v) is bool),
    "takes_parts": ("True or False", lambda v: type(v) is bool),
    "serial_preview_settings": (
        (
            "None or a mapping with the line settings in LINE_FIELDS, and with both of the"
            " cable's IDs or neither"
        ),
        lambda v: (
            v is None
            or (
                isinstance(v, Mapping)
                and set(v) in (set(SERIAL_FIELDS), set(LINE_FIELDS))
            )
        ),
    ),
    "line_framing": (
        "None or a LineFraming",
        lambda v: v is None or isinstance(v, LineFraming),
    ),
    "menu_speeds": (
        "a mapping from a driver's name to a tuple of different baud rates",
        lambda v: (
            isinstance(v, Mapping)
            and all(
                isinstance(speeds, tuple)
                and speeds
                and set(speeds) <= set(BAUD_RATES)
                and len(set(speeds)) == len(speeds)
                for speeds in v.values()
            )
        ),
    ),
    "identity_sequence": (
        (
            "None or an IdentitySequence: opening None or non-empty text, again_after a"
            " tuple of ContractViolation classes, and error_list and read_errors both"
            " given or neither"
        ),
        lambda v: v is None or (isinstance(v, IdentitySequence) and _sequence(v)),
    ),
    "never_cleared": ("True or False", lambda v: type(v) is bool),
    "short_sends": ("True or False", lambda v: type(v) is bool),
    "turns_on": ("True or False", lambda v: type(v) is bool),
    "no_class_requests": (
        "None or non-empty text: why the instrument gets no USBTMC class request",
        lambda v: v is None or _words(v),
    ),
    "unlisted_ids": (
        "None or non-empty text: what may be behind a product ID nobody lists",
        lambda v: v is None or _words(v),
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
    if cls.other_ids and cls.vid is None:
        raise TypeError(f"{name}.other_ids needs a vid")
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


# Driver's own methods that aren't hooks: what a driver calls or, for the transport
# and setup, what ``_check_transport`` and ``_check_identity_sequence`` check.
_NOT_HOOKS = frozenset(
    {
        "catalog_path",
        "index_path",
        "row_for",
        "rows_for_pid",
        "pids",
        "usb_ids",
        "open_transport",
        # Setup's own, checked with the sequence that lets a driver take part.
        "transport_to",
        "found_identity",
        "line_problem",
        "limit_notices_for",
        *_FRAMEWORK,
    }
)
# Every other public method Driver declares is a hook.
_HOOKS = frozenset(
    name
    for name, value in vars(Driver).items()
    if isinstance(value, (FunctionType, classmethod))
    and not name.startswith("_")
    and name not in _NOT_HOOKS
)
# The hooks an output-bearing driver must implement itself: the base versions would
# read as "nothing on", "no errors" and "nothing to frame".
_OUTPUT_HOOKS = (
    "make_safe",
    "emergency_off",
    "snapshot",
    "collect_errors",
    "begin_write",
    "end_write",
)
# The hooks a driver with a limits_model must implement itself: the base has no
# ratings to resolve "none" by, or to check a policy against.
_LIMITS_HOOKS = ("resolve", "check_policy")


def inherits(cls: type, owner: type, name: str) -> bool:
    """Whether ``cls`` has ``owner``'s ``name``, not one of its own."""
    return inspect.getattr_static(cls, name) is inspect.getattr_static(owner, name)


def own_methods(owner: type) -> list[str]:
    """The plain methods ``owner`` defines itself."""
    return [name for name, value in vars(owner).items() if inspect.isfunction(value)]


def check_kept(cls: type, owner: type, names: Iterable[str], why: str) -> None:
    """Refuse a class that overrides one of ``owner``'s ``names``, saying ``why``."""
    for name in names:
        if not inherits(cls, owner, name):
            raise TypeError(f"{cls.__qualname__} overrides {name}, {why}")


def check_hooks(cls: type, owner: type, hooks: Iterable[str]) -> None:
    """Check each of a driver class's ``hooks`` against its declaration in ``owner``,
    the one place its shape is written: a classmethod if the declaration is one, else
    a plain method; not async, nor a generator; and callable as declared, both with
    every parameter and with only those that have no default."""
    for hook in sorted(hooks):
        declared = inspect.getattr_static(owner, hook)
        value = inspect.getattr_static(cls, hook)
        where = f"{cls.__qualname__}.{hook}"
        if getattr(value, "__isabstractmethod__", False):
            # Not in __abstractmethods__ if it comes from an ordinary class.
            raise TypeError(f"{cls.__qualname__} must implement {hook}")
        if isinstance(declared, classmethod):
            if not isinstance(value, classmethod):
                raise TypeError(
                    f"{where} must be a classmethod, so it runs on the driver class"
                    f" with no instance, not {value!r}"
                )
            declared, value = declared.__func__, value.__func__
        if not _returns_plainly(value):
            raise TypeError(
                f"{where} must be a plain method, not async or a generator, since it"
                f" runs on the worker's thread and returns a plain value, not {value!r}"
            )
        wanted, given = _signature(declared), _signature(value)
        parameters = wanted.parameters.values()
        try:
            for call in (parameters, [p for p in parameters if p.default is p.empty]):
                given.bind(
                    *(p for p in call if p.kind in _POSITIONAL),
                    **{p.name: p for p in call if p.kind is p.KEYWORD_ONLY},
                )
        except TypeError:
            raise TypeError(
                f"{where} must take {wanted.format(quote_annotation_strings=False)},"
                f" not {given.format(quote_annotation_strings=False)}"
            ) from None


def _returns_plainly(function: object) -> bool:
    """Whether it's a function that is neither async nor a generator."""
    return isinstance(function, FunctionType) and not (
        inspect.iscoroutinefunction(function)
        or inspect.isasyncgenfunction(function)
        or inspect.isgeneratorfunction(function)
    )


def _signature(function: Callable[..., Any]) -> inspect.Signature:
    """Its signature, with the annotations as text, so none has to resolve."""
    return inspect.signature(function, annotation_format=Format.STRING)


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
    found: dict[str, _Tool] = {}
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
                f"{found[declaration.name].where} and {where} both declare the tool"
                f" {declaration.name!r}"
            )
        armable = declaration.armable
        if armable is not None and not (
            armable is False and declaration.effect is Effect.ENERGIZE
        ):
            raise TypeError(
                f"{where}: armable={armable!r} on a tool whose effect is"
                f" {declaration.effect!r}; an ENERGIZE tool is armable unless it"
                " declares armable=False, and no other tool is"
            )
        found[declaration.name] = _resolve(where, declaration)
    return [found[name] for name in sorted(found)]


def _resolve(where: str, declaration: _Declaration) -> _Tool:
    """The tool's models, from its annotations resolved now."""
    fn = declaration.fn
    try:
        hints = typing.get_type_hints(fn)
    except Exception as e:
        raise TypeError(
            f"{where}: its annotations don't resolve: {type(e).__name__}: {e}"
        ) from e
    _, call, args = _signature(fn).parameters
    if hints.get(call) is not CallContext:
        raise TypeError(
            f"{where}: {call} must be annotated CallContext, not {hints.get(call)!r}"
        )
    return _Tool(where, declaration, hints.get(args), hints.get("return"))


def _spec(found: _Tool, unit_name: str, driver: Driver | None) -> ToolSpec:
    """The tool as ``unit_name``'s, bound to ``driver``, or to none to check it."""
    declared = found.declaration
    name = f"{unit_name}_{declared.name}"
    passive = declared.effect is Effect.PASSIVE
    armable = declared.armable
    if armable is None:
        armable = declared.effect is Effect.ENERGIZE
    return ToolSpec(
        name=name,
        title=declared.title,
        description=inspect.cleandoc(declared.fn.__doc__ or ""),
        input_model=found.input_model,
        output_model=found.output_model,
        effect=declared.effect,
        read_only=passive and declared.read_only is not False,
        always_load=declared.always_load,
        handler=_bind(driver, name, found),
        unit=unit_name,
        targets=_writes_nothing if passive else _writes(unit_name),
        armable=armable,
        reads=passive
        or (driver is not None and declared.name in driver.sets_and_reads),
    )


def _check_schemas(
    name: str, input_model: type[BaseModel], output_model: type[ToolResult]
) -> None:
    """A tool's models each have an object at their schema's root, and its input
    refuses unknown keys."""
    for kind, model in (("input", input_model), ("output", output_model)):
        try:
            schema = model.model_json_schema()
        except Exception as e:  # such as a forward reference left over
            raise TypeError(
                f"{name}: its {kind} model {model.__name__} has no JSON schema:"
                f" {type(e).__name__}: {e}"
            ) from e
        if schema.get("type") != "object":
            raise TypeError(
                f"{name}: its {kind} model {model.__name__} must have an object at"
                f" its schema's root, not {schema.get('type')!r}"
            )
        if kind == "input" and (loose := _accepts_unknown_keys(model, schema)):
            raise TypeError(
                f"{name}: its input accepts unknown keys in {', '.join(loose)}: the"
                " arguments the user approves must be the ones the server acts on, so"
                " tool inputs subclass ToolInput (extra='forbid'), nested models"
                " included"
            )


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
    driver: Driver | None, name: str, found: _Tool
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
