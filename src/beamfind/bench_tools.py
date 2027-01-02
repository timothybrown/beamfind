"""The bench tools (Design 7.2, 9.2, 9.3, 10; plan Task 19): what the whole bench
offers, beside each unit's own tools.

- **bench_status** (PASSIVE, loaded upfront) reads only cached state: each worker's
  ``UnitState``, the lease and grant snapshots, and the journal, the last two in a
  thread with a time limit. It never queues behind a worker, so it answers while a
  unit is busy, and sends nothing to an instrument. Sessions appear by public ID and
  label, never by token. A unit's outputs come from its last snapshot, whose
  ``channels`` map gives each output's ``live`` state (the Keithley supply's shape,
  Task 15, with the channels of its layout):
  an off from before the panel could be used is ``last_read_off``, an on is
  ``last_read_on``, and ``said`` gives the age. An instrument with no ``local_key`` has a
  panel that can always be used. During a takeover every output is unknown. ``voltages`` takes the snapshot's own
  ``voltage_lines``, on the voltage left on an output that reads off, and adds when
  they were read. "Found on" is each output last read on with no
  entry in the unit's ``turned_on_by``. Intents with no outcome are reported,
  including those an earlier run left (read at start); nothing is replayed. Each
  unit's ``remote`` is ``taken_back`` while the lease manager records a takeover
  (``taken_back_snapshot``, read as the leases are), with the takeover's time;
  otherwise it is the worker's record (Task 31), which a press of the local key
  changes only at the unit's next call.
- **bench_log** (PASSIVE): the newest audit records.
- **bench_reserve** and **bench_release** (CONFIGURE) go through ``App.lease_call``,
  off the event loop. A release ends no grant, unless ``end_approval`` asks for it:
  then the session's own ends first, so it has ended even if the release is refused,
  by the server's argument validation too (its ``on_invalid``).
- **bench_reclaim** (ENERGIZE, so the user approves each call in Claude Code's
  prompt, and marked from its first release; Task 32) ends the takeovers the user
  made at units' panels: it saves the change (``LeaseManager.reclaim``; nothing is
  reclaimed if that fails), withdraws each unit's takeover notice (the worker's
  ``reclaimed``, unless a takeover was recorded since it read the worker's count
  before the save) and journals who approved it. It sends nothing to any
  instrument, enters no remote mode and reserves nothing: the unit's next write
  takes remote as any write does, and first runs on_connect's checks again (the
  mark the takeover left on the worker).
- **bench_safe** (CONFIGURE, never asks) requests a stop on all switchable outputs
  at once. Only these count toward ``all_off``. The summary lists fixed outputs
  in ``cannot_switch``. First it advances all bench_safe epochs together under every
  instrument's commit barrier (``App.begin_safe``), so every call made before it, an armed one
  that passed its grant check included, is refused at its commit; then it ends
  every arming grant, and submits each output-bearing unit's turn-off at SAFE
  priority on the ``safe`` route, past any lease, quarantine or drain. The worker
  picks the sequence: ``make_safe`` on a healthy unit, ``emergency_off`` (clear,
  identify, then off) on a quarantined or wedged one (ruling R1), and reopens once
  within the item after a USB replug. The waits are shielded, so a caller that goes
  away doesn't stop it, and each unit's outcome is caught on its own: one unit's
  failure never hides another's report, and an unreachable unit is reported with
  every switchable output unknown and the fault's report (Design 13).
  ``said`` says it in words, what's on or unknown first, and ``not_reached`` names those
  that didn't answer. ``all_off`` is false then, as for any other unknown.
  Nothing is reported off without a reading, nor once the instrument has stopped
  answering after it (``stopped_answering``).
- **bench_arm** (ENERGIZE, so the user approves it in Claude Code's prompt): any
  call ends the session's earlier grant first, refused or not (ruling R41), one the
  server's argument validation refuses included (its ``on_invalid``); then it reads
  arming's revocation epochs, each unit's takeover epoch included, and then the
  takeovers (a unit the user took back is refused until bench_reclaim), the
  envelope is checked against the bench file, each unit is identified
  (``ensure_identified``) and its generation recorded, and the grant is made,
  unless a bench_safe, the session ending, a newer bench_arm from the same session
  or a takeover of one of its units (even one reclaimed since) came while it
  waited. Nothing awaits between the grant and the return. Its result carries the
  grant's ID and expiry, never the grant or a token.
- **bench_armed_call** (CONFIGURE) runs only a unit's typed ENERGIZE tool, on an
  output-bearing unit, with the arming route and the session's own grant; the
  binding check is at the tool's commit (``App.authorize``). A tool declared
  ``armable=False`` (a raise of limits) is refused by name. Its targets, for the
  lease check, are that tool's unit, from the registry.
"""

import copy
import dataclasses
import json
import logging
import math
import time
from collections.abc import Callable, Iterable
from contextlib import suppress
from heapq import merge
from operator import itemgetter
from typing import TYPE_CHECKING, Annotated, Any, Literal

import anyio
import anyio.to_thread
from pydantic import (
    BaseModel,
    Discriminator,
    Field,
    GetPydanticSchema,
    StringConstraints,
    Tag,
    TypeAdapter,
    ValidationError,
    field_validator,
)

from beamfind.approval_text import checked_text_problem, normalize_checked_text
from beamfind.arming import (
    MAX_MINUTES,
    MIN_MINUTES,
    NO_SLEEP_CLOCK,
    NO_TIMER,
    NO_TIMER_UNDER_GRANT,
    LevelRange,
    Superseded,
    length_s,
    outside_limits,
)
from beamfind.config import ChannelLimit
from beamfind.effects import Effect
from beamfind.instruments.base import (
    SUMMARY_MAX,
    CallContext,
    Driver,
    OutputState,
    SafeReport,
    ToolError,
    ToolInput,
    ToolResult,
    ToolSpec,
    live_in,
    status_identity,
    stopped_answering,
)
from beamfind.journal import APPROVAL_ROUTES, Journal, JournalError
from beamfind.leases import (
    RESERVE_MAX_MINUTES,
    RESERVE_MIN_MINUTES,
    UNUSABLE_FILE,
    UNUSABLE_FILE_CAUSE,
    LeaseHeld,
)
from beamfind.output.readings import (
    MAY_BE_THEIRS,
    absence,
    adapter_absence,
    ours,
    timed_out,
    was_on,
    whose,
)
from beamfind.transports.base import TransportError
from beamfind.transports.discovery import DiscoveryError
from beamfind.words import UNTIL_SESSION_ENDS, ago, clock_or_date, listed
from beamfind.workers import (
    APPROVED_WAIT_S,
    NO_GRANT,
    PUT_BACK,
    Authority,
    Cancelled,
    Health,
    InstrumentWorker,
    Priority,
    Refused,
    SequenceContext,
    TransportFault,
    UnitState,
    UnitUnavailable,
    _reported,
)

if TYPE_CHECKING:
    from beamfind.app import App, SessionInfo

log = logging.getLogger(__name__)

# Builder's numbers: bench_safe's sequence deadline on each unit (turning the supply
# off reads six MEASURE replies, about 4 s; emergency_off adds a clear and an
# identity check); how long bench_status waits for the leases or the journal before
# reporting them unanswered; how many times it reads a unit whose connection changes
# under it before showing it as reconnecting; how many operations it lists;
# bench_log's limits.
SAFE_S = 30.0
STATUS_READ_S = 2.0
STATUS_READS = 3
# How long bench_status waits for sysfs, which it reads in a few milliseconds. The
# kernel can hold a read while it resets a USB device.
FOUND_READ_S = 0.25
RECENT_OPERATIONS = 10
NEWEST_OPERATIONS = 3  # bench_status without details
# last_approvals' key for an operation journaled before intents recorded the tool.
TOOL_NOT_RECORDED = "tool not recorded"
LOG_DEFAULT = 50
LOG_MAX = 500
LABEL_MAX = 100
PURPOSE_MAX = 200

INTERNAL_ERROR = "internal error (see the service log)"
NO_OUTPUTS = "the bench has no instrument with switchable outputs, so nothing was turned off or checked"
# The failures whose text is the user's to read, as the server reports them.
REPORTED = (
    ToolError,
    LeaseHeld,
    UnitUnavailable,
    Refused,
    Cancelled,
    TransportError,
    DiscoveryError,
)
_FIELDS = (("volts", "V"), ("amps", "A"))
# A unit's remote mode as bench_status shows it: the worker's record (Task 31), or
# taken_back while the lease manager records a takeover.
RemoteStatus = Literal["local", "held", "taken_back", "unknown"]
_PRINTABLE = r"^[^\x00-\x1f\x7f]+$"


def _text(most: int, what: str) -> Any:
    """Text shown to other sessions: 1 to ``most`` characters, no control
    characters, so it can't break a message it appears in."""
    return Annotated[
        str,
        StringConstraints(min_length=1, max_length=most, pattern=_PRINTABLE),
        Field(description=f"{what}: 1 to {most} characters, on one line"),
    ]


Label = _text(LABEL_MAX, "Who or what it is, as other sessions see it")
Purpose = _text(PURPOSE_MAX, "Why, as other sessions are told")


def _bound_kind(value: object) -> str:
    """Which kind a grant's entry is: a signed range names high or low; anything
    else is read as volts and amps, as every entry was before ranges."""
    if isinstance(value, LevelRange) or (
        isinstance(value, dict) and ("high" in value or "low" in value)
    ):
        return "range"
    return "volts_amps"


def _supply_grant_schema(schema, handler):
    """Describe the shared channel limit as it applies to a grant."""
    result = handler(schema)
    handler.resolve_ref_schema(result)["description"] = (
        "A supply channel's or a load input's maximum volts and amps, both given as"
        " numbers."
    )
    return result


# A grant's entry for one channel: the most volts and amps for a supply or a load, or
# a generator's signed range at its declared load.
GrantBound = Annotated[
    Annotated[
        ChannelLimit,
        Tag("volts_amps"),
        GetPydanticSchema(get_pydantic_json_schema=_supply_grant_schema),
    ]
    | Annotated[LevelRange, Tag("range")],
    Discriminator(_bound_kind),
]


def _empty(value: object) -> bool:
    return not value


def _shown(value: object) -> str:
    """A caller's text in a message: its repr, cut short."""
    text = repr(value)
    return text if len(text) <= 40 else f"{text[:37]}..."


def _unique(units: list[str]) -> list[str]:
    if len(set(units)) != len(units):
        raise ValueError("name each instrument once")
    return units


def _problems(error: ValidationError) -> str:
    """Each problem as "field.path: message", without the values given."""
    problems = []
    for e in error.errors(include_url=False, include_input=False):
        where = ".".join(str(part) for part in e["loc"])
        message = e["msg"].removeprefix("Value error, ")
        problems.append(f"{where}: {message}" if where else message)
    return "; ".join(problems)


def _summary(model: ToolResult, *compacts: Callable[[], dict]) -> str:
    """The model's JSON if it fits in SUMMARY_MAX, else the first of ``compacts``
    that fits. Cut at SUMMARY_MAX only if none fits. Each compact starts with the
    fields that must survive a cut."""
    text = model.model_dump_json()
    if len(text) <= SUMMARY_MAX:
        return text
    for compact in compacts:
        text = json.dumps(compact(), ensure_ascii=False, separators=(",", ":"))
        if len(text) <= SUMMARY_MAX:
            return text
    return text[: SUMMARY_MAX - 1] + "…"


def _labelled(notes: Iterable[tuple[str, str]]) -> list[str]:
    """Units' notes, as (unit, note), each text once, labelled with every unit that
    has it ("psa and psb: ..."), in the order first given: the same note on every
    unit of a bench, such as a connection's one-time note, is shown once."""
    units: dict[str, list[str]] = {}
    for unit, note in notes:
        names = units.setdefault(note, [])
        if unit not in names:
            names.append(unit)
    return [f"{listed(names)}: {note}" for note, names in units.items()]


def output_names(app: App, unit: str, snapshot: object = None) -> list[str]:
    """A unit's outputs: the channels the bench file sets limits for (a Keithley
    supply's name exactly its layout's: CH1 and CH2 on a 2220, CH1 to CH3 on a 2230),
    those its driver names, and any its snapshot names."""
    names = {
        *app.config.units[unit].limits,
        *getattr(app.drivers[unit], "switched", ()),
    }
    channels = snapshot.get("channels") if isinstance(snapshot, dict) else None
    if isinstance(channels, dict):
        names |= {name for name in channels if isinstance(name, str)}
    return sorted(names)


def outputs_of(
    app: App, unit: str, fresh: dict | None = None
) -> dict[str, OutputState]:
    """What the unit's last snapshot has of each output, or a ``fresh`` one."""
    return _outputs(app, unit, fresh or _copied(app.workers[unit].state.snapshot))


def outputs_on(app: App, unit: str) -> list[str]:
    return [name for name, live in outputs_of(app, unit).items() if live == "on"]


# Models shared by the results


class LeaseInfo(BaseModel):
    unit: str
    holder_id: str = Field(description="The holding session's public ID")
    label: str
    purpose: str
    until_epoch: float | None = Field(
        description="When the hold ends (Unix time); null while only a call holds it"
    )
    running: bool = Field(description="Whether the holder's call is running on it")


class GrantInfo(BaseModel):
    id: str
    session_id: str = Field(description="The granted session's public ID")
    label: str
    envelope: dict[str, dict[str, GrantBound]]
    seconds_left: float | None = Field(
        description="null when it lasts until the session ends"
    )
    shown: dict[str, list[str]] = Field(
        default_factory=dict,
        exclude_if=_empty,
        description=(
            "Each generator's signed range in the grant, as the user approved it;"
            " left out when the grant names none"
        ),
    )


class Operation(BaseModel):
    """An energizing or destructive operation from the journal."""

    op_id: str
    unit: str
    effect: str
    route: str = Field(description="How it was approved: prompt or arming")
    label: str
    tool: str | None = Field(
        default=None, description="The tool that asked (not recorded before Design 8)"
    )
    session_id: str | None
    grant_id: str | None
    channels: list[str]
    wall_time: float = Field(description="When its intent was journaled (Unix time)")
    status: str = Field(description="done, failed, unknown, or pending (no outcome)")
    outcome_wall_time: float | None


class IncompleteOperation(Operation):
    from_earlier_run: bool = Field(
        description="Left by the service before its last start; never replayed"
    )


# An output in bench_status. ``last_read_off`` and ``last_read_on`` claim only what was
# read: the panel could be used since.
LastState = OutputState | Literal["last_read_on", "last_read_off"]


class UnitStatus(BaseModel):
    name: str
    driver: str
    model: str | None = Field(
        description="The model read when identifying the instrument"
        " (null if the instrument isn't identified on this connection)"
    )
    firmware: str | None = Field(
        description="The firmware read when identifying the instrument"
        " (null if the instrument isn't identified on this connection)"
    )
    connected: bool
    last_answered: float | None = Field(default=None, description="Unix time")
    said: str | None = Field(
        default=None,
        exclude_if=lambda line: line is None,
        description="How old all this is, in words. Say so when you rely on it",
    )
    health: Health
    health_reason: str | None
    health_since: float | None = Field(description="Unix time")
    generation: int = Field(description="The connection generation")
    busy: str | None = Field(description="The call running on it now")
    busy_since: float | None = Field(description="Unix time")
    queued: int
    snapshot: dict[str, Any] | None = Field(
        description="Last readings with the same live verdicts as outputs"
    )
    observed_at: float | None = Field(description="When the snapshot was read")
    panel_handed_back_since_read: bool = Field(
        default=False,
        description="The panel could be used after the readings at observed_at",
    )
    outputs: dict[str, LastState] = Field(
        description="off: it read off while Beamfind kept the user from the panel. A"
        " press of the panel's local key since then shows only at the next call to the"
        " instrument. last_read_on and last_read_off: it read so at observed_at, and the"
        " panel could be used since. All unknown during a takeover."
    )
    last_read: dict[str, str] = Field(
        default_factory=dict,
        exclude_if=_empty,
        description="What each unknown output last read, and when. It may have changed",
    )
    voltages: dict[str, str] = Field(
        default_factory=dict,
        exclude_if=_empty,
        description=(
            "Outputs that read off with voltage still on their terminals, or whose"
            " voltage wasn't read, and when"
        ),
    )
    found_on: list[str] = Field(
        description="Outputs last read on that this service didn't turn on since it"
        f" started. The notices say what's known of each. {MAY_BE_THEIRS}"
    )
    no_timer: list[str] = Field(
        default_factory=list,
        description=(
            "Outputs last read on with their output timer off (timer_s none, or the"
            " panel's): they stay on until turned off"
        ),
    )
    notices: list[str]
    limits: dict[str, dict[str, float | str | bool]] = Field(
        description=(
            "Each channel's limits from the bench file, as the instrument's driver reads"
            ' them: a number, "none" where only the rating bounds it, and the'
            " instrument's own caps asked for"
        )
    )
    limit_lines: list[str] = Field(
        default_factory=list,
        exclude_if=_empty,
        description=(
            "The limits in words, as shown everywhere, for an instrument whose driver"
            " writes them: a generator's signed ranges at the declared load, or a"
            " load's volts, amps and watts; left out for others"
        ),
    )
    lease: LeaseInfo | None
    remote: RemoteStatus = Field(
        description=(
            "Remote mode as last left or found: local, held (in remote while a"
            " session holds it), taken_back (the user took the panel back) or"
            " unknown (after a fault, or where only the instrument's own key ends"
            " remote)"
        )
    )
    remote_since: float | None = Field(description="Unix time")


# Inputs and results


class NoArgs(ToolInput):
    pass


class StatusArgs(ToolInput):
    details: bool = Field(
        False,
        strict=True,
        description=(
            f"Also give all of the last {RECENT_OPERATIONS} operations, and the last"
            " approval of each tool"
        ),
    )


class BenchStatus(ToolResult):
    now: float = Field(description="Unix time")
    units: list[UnitStatus]
    leases: list[LeaseInfo]
    grants: list[GrantInfo]
    incomplete: list[IncompleteOperation] = Field(
        description="Intents with no outcome: their effect is unknown"
    )
    recent_operations: list[Operation] = Field(
        description=(
            f"Oldest first: the newest {NEWEST_OPERATIONS}, this session's own newest,"
            f" and any of the last {RECENT_OPERATIONS} that failed or ended unknown."
            f" With details, all of the last {RECENT_OPERATIONS}"
        )
    )
    last_approvals: dict[str, Operation] | None = Field(
        default=None,
        exclude_if=lambda approvals: approvals is None,
        description=(
            "Only with details."
            " Each tool's newest operation approved in Claude Code's prompt or under"
            " an arming grant, keyed by the tool's name (or 'tool not recorded',"
            " for one journaled before intents recorded it)"
        ),
    )
    journal_diagnostics: list[str]
    notices: list[str] = Field(description="The service's own problems")
    not_set_up: str | None = Field(
        None,
        exclude_if=lambda line: line is None,
        description=(
            "USB instruments that are plugged in and aren't in the bench file, that"
            " Beamfind couldn't look, or that nothing is set up yet. Nothing was sent"
        ),
    )

    def summary(self) -> str:
        """Its JSON if that fits; else the compact form, with each unit's notices
        as text, or if that doesn't fit, as counts (``_compact``). Include model
        and firmware when there is room after the other fields."""
        return _summary(
            self,
            lambda: self._compact(notice_texts=True, show_identities=True),
            lambda: self._compact(notice_texts=True),
            lambda: self._compact(notice_texts=False, show_identities=True),
            lambda: self._compact(notice_texts=False),
        )

    def _compact(self, *, notice_texts: bool, show_identities: bool = False) -> dict:
        """In priority order, so a cut at SUMMARY_MAX takes the least: each unit's
        bounded fields; the incomplete operations, grants and leases; how old each
        unit's state is, in words; the count of
        the journal's problems; the notes, such as a connection's one-time notes;
        each unit's notices, as text or counts; the service's own notice count;
        then each identified unit's model and firmware if they fit."""
        compact = {
            "units": [
                {
                    "name": u.name,
                    "health": u.health,
                    "connected": u.connected,
                    "busy": u.busy,
                    "queued": u.queued,
                    "observed_at": u.observed_at,
                    "panel_handed_back_since_read": u.panel_handed_back_since_read,
                    "outputs": u.outputs,
                    **({"voltages": u.voltages} if u.voltages else {}),
                    "no_timer": u.no_timer,
                    "found_on": u.found_on,
                    "lease": None if u.lease is None else u.lease.holder_id,
                    "remote": u.remote,
                }
                | ({"limit_lines": u.limit_lines} if u.limit_lines else {})
                # Those with an output on first, since a cut may take the last ones.
                for u in sorted(self.units, key=lambda u: not _lit(u))
            ],
            "incomplete": [op.op_id for op in self.incomplete],
            "grants": [
                {"id": g.id, "session_id": g.session_id, "label": g.label}
                | ({"shown": g.shown} if g.shown else {})
                for g in self.grants
            ],
            "leases": [
                {"unit": e.unit, "holder_id": e.holder_id, "label": e.label}
                for e in self.leases
            ],
            # Behind every unit's outputs, which a cut mustn't take.
            "said": {u.name: u.said for u in self.units if u.said},
            "journal_diagnostics": len(self.journal_diagnostics),
            "notes": self.notes,
            "unit_notices": {
                u.name: list(u.notices) if notice_texts else len(u.notices)
                for u in self.units
            },
            "notices": len(self.notices),
            **({"not_set_up": self.not_set_up} if self.not_set_up else {}),
            "more": "the structured result has every field",
        }
        if show_identities:
            compact["unit_identities"] = {
                u.name: {"model": u.model, "firmware": u.firmware}
                for u in self.units
                if u.model is not None
            }
        return compact


class LogArgs(ToolInput):
    limit: int = Field(
        LOG_DEFAULT,
        ge=1,
        le=LOG_MAX,
        strict=True,
        description=f"How many records, 1 to {LOG_MAX}",
    )


class LogResult(ToolResult):
    records: list[dict[str, Any]] = Field(description="Oldest first")


class ReserveArgs(ToolInput):
    instruments: list[str] = Field(
        min_length=1, description="The instruments to hold, each once"
    )
    minutes: float = Field(
        ge=RESERVE_MIN_MINUTES,
        le=RESERVE_MAX_MINUTES,
        allow_inf_nan=False,
        strict=True,
        description=(
            f"How long, {RESERVE_MIN_MINUTES:g} to {RESERVE_MAX_MINUTES:g} minutes"
        ),
    )
    purpose: Purpose
    label: Label

    @field_validator("instruments")
    @classmethod
    def _each_once(cls, units: list[str]) -> list[str]:
        return _unique(units)


class ReserveResult(ToolResult):
    units: list[str]
    leases: list[LeaseInfo] = Field(description="Each instrument's hold now")


class ReleaseArgs(ToolInput):
    instruments: list[str] = Field(
        min_length=1, description="The instruments to release"
    )
    end_approval: bool = Field(
        default=False,
        description=(
            "Also give up this session's whole approval from bench_arm, whichever"
            " instruments are named. Set it when the whole test is over, or before the"
            " user rewires, not between tests"
        ),
    )

    @field_validator("instruments")
    @classmethod
    def _each_once(cls, units: list[str]) -> list[str]:
        return _unique(units)


class ReleaseResult(ToolResult):
    released: list[str] = Field(
        description="The instruments this session's lease ended on"
    )
    leases: list[LeaseInfo] = Field(description="Holds still on those instruments")
    approval_ended: bool = Field(
        description=(
            "True if end_approval ended an approval of this session. False if it had"
            " none in force or end_approval wasn't set. No output was turned off"
        )
    )


class ReclaimArgs(ToolInput):
    instruments: list[str] = Field(
        min_length=1,
        description="The instruments whose panels the user took back, each once",
    )

    @field_validator("instruments")
    @classmethod
    def _each_once(cls, units: list[str]) -> list[str]:
        return _unique(units)


class ReclaimResult(ToolResult):
    reclaimed: list[str] = Field(
        description="The instruments Beamfind can control again after the user took them back"
    )
    not_taken_back: list[str] = Field(
        description="The instruments given that weren't taken back, left as they were"
    )


class BenchSafeResult(ToolResult):
    all_off: bool = Field(
        description=(
            "True only when there is at least one switchable output and all"
            " switchable outputs read off. An unread output is unknown. Check"
            " cannot_switch for outputs that can still drive the circuit."
        )
    )
    said: str = Field(
        default="",
        description="What's on or unknown first. Tell the user this",
    )
    not_reached: list[str] = Field(
        default_factory=list,
        description="The instruments that didn't answer: their outputs are unknown",
    )
    units: dict[str, SafeReport]

    def summary(self) -> str:
        # The outputs no turn-off reaches, such as a generator's fixed outputs,
        # which stay live whatever the rest read; named only where there are any.
        fixed = {
            name: r.cannot_switch for name, r in self.units.items() if r.cannot_switch
        }
        return _summary(
            self,
            lambda: {
                **({"said": self.said} if self.said else {}),
                "all_off": self.all_off,
                "outputs": {name: r.outputs for name, r in self.units.items()},
                **({"cannot_switch": fixed} if fixed else {}),
                # Then each unit's notes too, labelled (``_labelled``): the first
                # result on a connection carries its one-time notes in its unit's
                # report.
                "notes": [
                    *self.notes,
                    *_labelled(
                        (name, note)
                        for name, report in self.units.items()
                        for note in report.notes
                    ),
                ],
                "more": "the structured result has every reading and error",
            },
        )


class ArmArgs(ToolInput):
    envelope: dict[str, dict[str, GrantBound]] = Field(
        description=(
            "Give bounds by instrument and channel, within the bench limits."
            " For a generator give low and high voltages at its declared load."
            " For a supply or a load give maximum volts and amps."
        )
    )
    minutes: (
        Annotated[float, Field(strict=True, allow_inf_nan=False)]
        | Literal[UNTIL_SESSION_ENDS]
    ) = Field(
        description=(
            f'How long it lasts. For a test give "{UNTIL_SESSION_ENDS}", so it doesn\'t'
            f" run out partway. If the user wants an end, give {MIN_MINUTES:g} to"
            f" {MAX_MINUTES:g} minutes"
        ),
    )
    label: Label
    notes: list[str] | None = Field(
        default=None,
        description=(
            "For a generator or a load, copy grant_notes exactly and in order from"
            " its preview with grant supplied. With several instruments, keep each"
            " one's lines together, the instruments in any order. Omit notes for"
            " supplies alone."
        ),
    )


class ArmResult(ToolResult):
    grant_id: str
    label: str
    envelope: dict[str, dict[str, GrantBound]]
    generations: dict[str, int] = Field(
        description="The connection number for each instrument when Beamfind identified it"
    )
    minutes: float | Literal[UNTIL_SESSION_ENDS]
    seconds_left: float | None = Field(
        description="null when it lasts until the session ends"
    )
    expires_at: float | None = Field(
        description="Unix time, null when it lasts until the session ends"
    )
    shown: dict[str, list[str]] = Field(
        default_factory=dict,
        exclude_if=_empty,
        description=(
            "Each generator's signed range in the grant, as the user approved it;"
            " left out when the grant names none"
        ),
    )

    def summary(self) -> str:
        """Its JSON if that fits; else the grant first and the notes last, so a cut
        at SUMMARY_MAX takes notes, never the grant's ID, however many notes a
        first arm over many units carries."""
        return _summary(
            self,
            lambda: {
                "grant_id": self.grant_id,
                "label": self.label,
                "minutes": self.minutes,
                "seconds_left": self.seconds_left,
                "expires_at": self.expires_at,
                "generations": self.generations,
                "envelope": {
                    unit: {name: limit.model_dump() for name, limit in channels.items()}
                    for unit, channels in self.envelope.items()
                },
                **({"shown": self.shown} if self.shown else {}),
                "notes": self.notes,
            },
        )


class ArmedCallArgs(ToolInput):
    tool: str = Field(
        description=(
            "An instrument tool that can run under a grant, such as supply_output_on"
            " or supply_set_live to change a live channel"
        )
    )
    arguments: dict[str, Any] = Field(description="That tool's own arguments")


class ArmedCallResult(ToolResult):
    tool: str
    grant_id: str
    result: dict[str, Any] = Field(description="The tool's own result")


# bench_status


async def _read[T](
    fn: Callable[[], T],
    what: str,
    problems: list[str],
    within_s: float = STATUS_READ_S,
) -> T | None:
    """``fn()`` in a thread, for at most ``within_s``; on a failure or a timeout,
    a line in ``problems`` and None."""
    with anyio.move_on_after(within_s):
        try:
            return await anyio.to_thread.run_sync(fn, abandon_on_cancel=True)
        except (JournalError, OSError) as e:
            problems.append(f"couldn't read {what}: {e}")
            return None
        except Exception:
            log.exception("bench_status: couldn't read %s", what)
            problems.append(f"couldn't read {what}: {INTERNAL_ERROR}")
            return None
    problems.append(f"{what} didn't answer within {within_s:g} s")
    return None


async def _not_set_up(app: App, on_usb: dict[str, bool]) -> str | None:
    """The line on what's plugged in and not set up, that it couldn't be read, or that
    the bench file has no instrument yet. ``on_usb`` says which of the bench file's own
    are there."""
    from beamfind.setup_tools import found_not_set_up  # it imports this module

    problems: list[str] = []
    seen: dict[str, bool] = {}  # its own, since a read that's given up goes on
    line = await _read(
        lambda: found_not_set_up(app, seen),
        "the list of USB instruments",
        problems,
        FOUND_READ_S,
    )
    if problems:
        return f"Beamfind can't tell what else is plugged in by USB: {problems[0]}."
    on_usb |= seen
    # An instrument taken out of the file runs until the restart.
    if line is None and not app.file_config.units and not app.workers:
        return "No instruments are set up yet. /mcp__beamfind__setup adds them."
    return line


def _copied(snapshot: object) -> dict | None:
    """A copy of a unit's snapshot, which the worker's thread may be storing: tried
    again if it changed while being copied, else None (every output unknown)."""
    if not isinstance(snapshot, dict):
        return None
    for _ in range(3):
        try:
            return copy.deepcopy(snapshot)
        except RuntimeError:  # changed size while being copied
            continue
    return None


def _outputs(app: App, unit: str, snapshot: dict | None) -> dict[str, OutputState]:
    names = output_names(app, unit, snapshot)
    return {name: live_in(snapshot, name) for name in names}


def _remote(
    app: App, name: str, taken_back: dict[str, dict] | None
) -> tuple[RemoteStatus, float | None]:
    """The unit's remote mode and since when: ``taken_back`` while the lease manager
    records a takeover on it (``taken_back`` None: it didn't answer), else the
    worker's record. Read without the worker's lock, so the pair may be from either
    side of a change the worker is making."""
    record = None if taken_back is None else taken_back.get(name)
    if record is not None:
        since = record.get("since_epoch")
        number = isinstance(since, (int, float)) and not isinstance(since, bool)
        return "taken_back", float(since) if number else None
    state = app.workers[name].state
    return state.remote, state.remote_since


def _timer_off(snapshot: object, channel: str) -> bool:
    """Whether the snapshot read ``channel``'s output timer off (False, not None)."""
    channels = snapshot.get("channels") if isinstance(snapshot, dict) else None
    entry = channels.get(channel) if isinstance(channels, dict) else None
    return isinstance(entry, dict) and entry.get("timer_on") is False


def _unit_status(
    app: App,
    name: str,
    leases: dict[str, LeaseInfo],
    taken_back: dict[str, dict] | None,
    *,
    unplugged: bool = False,
) -> UnitStatus:
    """One unit, from its cached state alone, read without the worker's lock. The
    generation is read before the snapshot and again after it: a new connection
    drops the snapshot before it moves the generation (``InstrumentWorker._open``),
    so the snapshot shown is never from a connection before the generation shown,
    and a generation that hasn't moved by the second read means it isn't from one
    after it either. If it moved, the unit is read again, up to STATUS_READS times;
    if it never settles, the unit is shown as reconnecting, its outputs unknown. One that's
    ``unplugged`` is shown as its next call will find it."""
    state = app.workers[name].state
    driver = app.drivers[name]
    for _ in range(STATUS_READS):
        generation = state.generation
        identity = state.identity
        # A limits change replaces the configuration without moving the connection
        # generation. Use one set of policies for every rendering of a signed range.
        limits = _limits(driver)
        notices = list(state.notices)
        notices.extend(driver.limit_notices_for(limits))
        frozen = app.frozen_notice()
        if frozen is not None:
            notices.append(frozen)
        connected = state.connected
        health = state.health
        health_reason = state.health_reason
        health_since = state.health_since
        snapshot = _copied(state.snapshot)
        snapshot_at = state.snapshot_at
        turned_on_by = dict(state.turned_on_by)
        if state.generation == generation:
            break
    else:
        # Never paired: show neither connection's state. Unknown, never off.
        generation = state.generation
        identity = None
        snapshot = None
        snapshot_at = None
        turned_on_by = {}
        notices.append(
            f"{name} is reconnecting: its connection changed at each of"
            f" {STATUS_READS} reads, so its outputs are unknown here; call again"
        )
    if unplugged:
        connected, health = False, Health.ABSENT
        health_reason = health_since = snapshot = snapshot_at = None
    model, firmware = status_identity(identity)
    remote, remote_since = _remote(app, name, taken_back)
    outputs = _outputs(app, name, snapshot) if driver.output_bearing else {}
    found_on = [
        n for n, live in outputs.items() if live == "on" and n not in turned_on_by
    ]
    said = whose(state, found_on)
    said += [ours(state, name) for name in state.left_on if name not in found_on]
    notices += [line for line in said if line not in notices]
    observed = None if snapshot is None else snapshot.get("observed_at")
    if not isinstance(observed, (int, float)) or isinstance(observed, bool):
        observed = snapshot_at
    # A driver's lines about the voltage on outputs that read off, with their
    # reading's time. They stand only as long as the snapshot they came with.
    left = {} if snapshot is None else snapshot.pop("voltage_lines", {})
    read = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(observed))
    return UnitStatus(
        name=name,
        driver=driver.unit.driver,
        model=model,
        firmware=firmware,
        connected=connected,
        last_answered=state.last_answered,
        health=health,
        health_reason=health_reason,
        health_since=health_since,
        generation=generation,
        busy=state.busy,
        busy_since=state.busy_since,
        queued=state.queued,
        snapshot=snapshot,
        observed_at=observed,
        outputs=outputs,
        last_read={
            name: last
            for name, live in outputs.items()
            if live == "unknown" and (last := _history(state, name))
        },
        voltages={name: f"{line} Read at {read}." for name, line in left.items()},
        found_on=found_on,
        no_timer=[
            channel
            for channel, live in outputs.items()
            if live == "on" and _timer_off(snapshot, channel)
        ],
        notices=notices,
        limits=limits,
        limit_lines=driver.limit_lines(policies=limits),
        lease=leases.get(name),
        remote=remote,
        remote_since=remote_since,
    )


def _history(state: UnitState, output: str) -> str | None:
    """What an output last read, "on at 10:02:11", unless Beamfind turned it on since."""
    # Off first: one call that read both read it on before its OFF.
    times = {"off": state.off_at.get(output, 0), "on": state.on_at.get(output, 0)}
    live, at = max(times.items(), key=itemgetter(1))
    turned = state.own_on.get(output)
    if not at or (turned and live == "off"):
        return None
    return f"{live} at {clock_or_date(at)}"


def _limits(driver: Driver) -> dict[str, dict[str, float | str | bool]]:
    """Read every channel's policy from the same configuration."""
    if driver.limits_model is None:
        return {}
    unit = driver.unit
    return {ch: dict(driver._read_policy(unit, ch)) for ch in unit.limits}


def _lease_infos(entries: list[dict], problems: list[str]) -> list[LeaseInfo]:
    infos = []
    for entry in entries:
        try:
            infos.append(LeaseInfo.model_validate(entry))
        except ValidationError:
            problems.append(f"a lease on {_shown(entry.get('unit'))} couldn't be shown")
    return infos


def _operations(records: list[dict], problems: list[str]) -> list[Operation]:
    shown = []
    for record in records:
        try:
            shown.append(Operation.model_validate(record))
        except ValidationError:
            problems.append(
                f"operation {_shown(record.get('op_id'))}'s record couldn't be shown"
            )
    return shown


def _read_journal(journal: Journal) -> tuple[list[dict], list[str]]:
    return journal.operations(), journal.diagnostics


def held_since_read(
    remote: RemoteStatus, remote_since: float | None, observed_at: float | None
) -> bool:
    """A new hold cannot protect readings from before the user had the panel."""
    return (
        remote == "held"
        and remote_since is not None
        and observed_at is not None
        and remote_since <= observed_at
    )


def _own_timers_over(app: App, unit: UnitStatus) -> None:
    """An output that read on, and that its own timer has turned off since, is unknown."""
    state = app.workers[unit.name].state
    for name, live in unit.outputs.items():
        if live == "on" and timed_out(state, name, app.wall()):
            unit.outputs[name] = "unknown"
            unit.snapshot["channels"][name]["live"] = "unknown"
            unit.last_read[name] = f"on at {clock_or_date(unit.observed_at)}"


def _panel_outputs(
    unit: UnitStatus,
    *,
    locked: bool,
    takeover_known: bool,
    old_on: LastState = "last_read_on",
) -> None:
    """Label what was read before the panel could be used, even when the driver stored
    its snapshot just after returning to local. ``locked``: Beamfind's remote mode
    keeps the user from this panel. A put-back takes it for a moment right behind a stop.
    ``old_on`` is the word for an old on. The door's readers know it as ``on``, with the
    time it was read."""
    putting_back = unit.remote == "unknown" and unit.busy == PUT_BACK.label
    returned = unit.remote == "local" or putting_back
    usable = not locked or (takeover_known and returned)
    if usable and unit.observed_at is not None:
        unit.panel_handed_back_since_read = True
        old = {"on": old_on, "off": "last_read_off"}
        for name, live in unit.outputs.items():
            if live in old:
                unit.outputs[name] = old[live]
                unit.snapshot["channels"][name]["live"] = old[live]
        return
    if takeover_known and held_since_read(
        unit.remote, unit.remote_since, unit.observed_at
    ):
        return
    # The worker records local for both kinds of hand-back. Without the
    # takeover records we cannot distinguish them.
    unknown = not takeover_known or unit.remote == "taken_back"
    for name, live in unit.outputs.items():
        if live == "off" or (unknown and live == "on"):
            unit.outputs[name] = "unknown"
            unit.voltages.pop(name, None)
            unit.snapshot["channels"][name]["live"] = "unknown"


def _idle_since(state: UnitState, began: float) -> bool:
    """Whether nothing has run on it that could have taken it off USB or found it back."""
    quiet = state.health is Health.OK and state.busy is None and not state.queued
    return quiet and (state.last_answered or 0) < began


def _silent_adapters(app: App, absent: dict[str, InstrumentWorker]) -> list[str]:
    """Each adapter that didn't answer, once, unless something behind it has since."""
    lines = {}
    for worker in absent.values():
        since = worker.state.no_answer_at
        answered = (
            app.workers[name].state.last_answered or 0
            for name in worker.behind_adapter()
            if name in app.workers
        )
        if worker.state.adapter_silent and max(answered, default=0) < since:
            lines[worker.unit.address] = adapter_absence(worker)
    return list(lines.values())


def _lit(unit: UnitStatus) -> list[str]:
    return [n for n, live in unit.outputs.items() if live in ("on", "last_read_on")]


def _age(unit: UnitStatus, now: float) -> str | None:
    """How long ago it answered, and what was on then."""
    if unit.last_answered is None:
        return None
    age = now - unit.last_answered
    said = f"{'Answered' if age < 60 else 'Last answered'} {ago(age)}"
    on = _lit(unit)
    if on:
        was = f"{listed(on)} {'was' if len(on) == 1 else 'were'} on"
        read = unit.observed_at or unit.last_answered
        then = unit.last_answered - read < 5  # in the same call
        said += f": {was} then" if then else f". {was} at {clock_or_date(read)}"
    asked = age < 60 or unit.busy or unit.health is not Health.OK
    return f"{said}." if asked else f"{said}. Nobody has asked since."


async def _bench_status(call: CallContext, args: StatusArgs) -> BenchStatus:
    app = call.app
    assert app.leases is not None and app.journal is not None
    on_usb: dict[str, bool] = {}
    began = app.wall()
    # First, so what follows is no older for it.
    not_set_up = await _not_set_up(app, on_usb)
    notices = list(app.notices)
    frozen = app.frozen_notice()
    if frozen is not None:
        notices.append(frozen)
    waiting = list(app.waiting_for_restart)
    if waiting:
        notices.append(
            f"the bench file has edits waiting for a restart: {'; '.join(waiting)}."
            " Call bench_restart when the bench is idle to load them"
        )
    leases = _lease_infos(
        await _read(app.leases.snapshot, "the leases", notices) or [], notices
    )
    by_unit = {lease.unit: lease for lease in leases}
    taken_back = await _read(
        app.leases.taken_back_snapshot, "the takeover records", notices
    )
    now = app.wall()
    unplugged = {
        name
        for name, there in on_usb.items()
        if not there and _idle_since(app.workers[name].state, began)
    }
    units = [
        _unit_status(app, name, by_unit, taken_back, unplugged=name in unplugged)
        for name in sorted(app.workers)
    ]
    for unit in units:
        _own_timers_over(app, unit)
        driver = app.drivers[unit.name]
        locked = driver.local_key is not None
        if locked or driver.output_bearing:
            _panel_outputs(unit, locked=locked, takeover_known=taken_back is not None)
    absent = {
        unit.name: app.workers[unit.name]
        for unit in units
        if unit.health is Health.ABSENT
        and app.workers[unit.name].state.no_answer_at is not None
    }
    for unit in units:
        worker = absent.get(unit.name)
        if unit.name in unplugged:
            unknown = " Its outputs are unknown." if unit.outputs else ""
            was = was_on(app.workers[unit.name])[1]
            unit.said = (
                f"{unit.name} isn't on USB now, so it's switched off or unplugged."
                f"{unknown}{was}"
            )
        elif worker and (was_on(worker)[0] or not worker.state.adapter_silent):
            unit.said = absence(worker, there=on_usb.get(unit.name, False))
        else:
            unit.said = _age(unit, now)
            if unit.health is not Health.OK and not _lit(unit):
                was = was_on(app.workers[unit.name])[1]
                unit.said = f"{unit.said or ''}{was}".strip() or None
    grants = [GrantInfo.model_validate(grant) for grant in app.arming.snapshot()]
    diagnostics: list[str] = []
    journal = app.journal
    read = await _read(lambda: _read_journal(journal), "the journal", diagnostics)
    earlier = {intent.get("op_id") for intent in app.incomplete}
    if read is None:
        # The intents read at start are still reported (brief: on start).
        records = [
            dict(intent, status="pending", outcome_wall_time=None)
            for intent in app.incomplete
        ]
        operations = _operations(records, diagnostics)
        recent: list[Operation] = []
    else:
        records, found = read
        diagnostics[:0] = found
        operations = _operations(records, diagnostics)
        recent = operations[-RECENT_OPERATIONS:]
        if not args.details:
            # A caller that lost its answer looks here for what its call did.
            me = None if call.session is None else call.session.public_id
            own = [op for op in operations if op.session_id == me][-1:]
            wrong = [op for op in recent if op.status in ("failed", "unknown")]
            shown = {op.op_id for op in (*own, *wrong, *recent[-NEWEST_OPERATIONS:])}
            recent = [op for op in operations if op.op_id in shown]
    incomplete = [
        IncompleteOperation(**op.model_dump(), from_earlier_run=op.op_id in earlier)
        for op in operations
        if op.status == "pending"
    ]
    # Per tool (Design 8), so a raise doesn't hide the last output_on.
    approvals: dict[str, Operation] = {}
    if read is not None:
        for op in operations:
            if op.route in APPROVAL_ROUTES:
                # Oldest first, so the newest stays; one journaled before the tool
                # was recorded is shown under TOOL_NOT_RECORDED.
                approvals[op.tool or TOOL_NOT_RECORDED] = op
    # Each unit's notes for its connection's first result, if no result has carried
    # them yet: taken last, with no I/O, so nothing between loses them. The same
    # note on several units is shown once (``_labelled``).
    notes = _labelled(
        (name, note)
        for name in sorted(app.workers)
        for note in app.workers[name].take_connection_notes()
    )
    return BenchStatus(
        notes=[*_silent_adapters(app, absent), *notes],
        now=now,
        units=units,
        leases=leases,
        grants=grants,
        incomplete=incomplete,
        recent_operations=recent,
        last_approvals=approvals if args.details else None,
        journal_diagnostics=diagnostics,
        notices=notices,
        not_set_up=not_set_up,
    )


# bench_log


def _newest(app: App, limit: int) -> list[dict]:
    """From the audit log and setup's own, each in its own order."""
    assert app.journal is not None
    logs = [log.recent_audit(limit) for log in (app.journal, app.setup_log)]
    return list(merge(*logs, key=itemgetter("wall_time")))[-limit:]


async def _bench_log(call: CallContext, args: LogArgs) -> LogResult:
    try:
        # The disk reads' own threads (``App.disk_read_limiter``), never a
        # default one, which a turn-off needs.
        records = await anyio.to_thread.run_sync(
            _newest, call.app, args.limit, limiter=call.app.disk_read_limiter
        )
    except JournalError as e:
        raise ToolError(
            f"couldn't read the audit log: {e}",
            next_step="check the state directory; bench_status shows the journal's"
            " diagnostics",
        ) from e
    return LogResult(records=records)


# bench_reserve and bench_release


def _known(app: App, units: list[str]) -> None:
    unknown = [unit for unit in units if unit not in app.config.units]
    if unknown:
        raise Refused(
            f"{', '.join(_shown(u) for u in unknown)} isn't in the bench file."
            f" The instruments are {', '.join(sorted(app.config.units)) or 'none'}"
        )


async def _bench_reserve(call: CallContext, args: ReserveArgs) -> ReserveResult:
    app = call.app
    assert app.leases is not None
    units = list(args.instruments)
    _known(app, units)
    try:
        await app.lease_call(
            app.leases.reserve,
            units,
            call.session.token,
            args.label,
            args.minutes,
            args.purpose,
        )
    except OSError as e:
        raise ToolError(
            f"the reservation couldn't be saved ({e.strerror or e}), so nothing was"
            " reserved",
            next_step="check the state directory's disk and permissions",
        ) from e
    entries = await app.lease_call(app.leases.snapshot)
    return ReserveResult(
        units=units,
        leases=[LeaseInfo.model_validate(e) for e in entries if e["unit"] in units],
    )


APPROVAL_ENDED = "This session's approval has ended all the same, if it had one"


def _give_up(app: App, session: SessionInfo) -> bool:
    """End the session's grant for bench_release: whether one was in force."""
    return app.arming.revoke_session(session.token, "given up with bench_release")


def _release_refused(app: App) -> Callable[[SessionInfo, dict], str | None]:
    """bench_release's ``on_invalid``: a call that gives the approval up does so even
    if its other arguments are refused."""

    def end_the_approval(session: SessionInfo, arguments: dict) -> str | None:
        with suppress(ValidationError):  # read as ReleaseArgs reads it
            if TypeAdapter(bool).validate_python(arguments.get("end_approval", False)):
                _give_up(app, session)
                return APPROVAL_ENDED
        return None

    return end_the_approval


async def _bench_release(call: CallContext, args: ReleaseArgs) -> ReleaseResult:
    # First, so nothing that refuses the release leaves the approval standing.
    ended = args.end_approval and _give_up(call.app, call.session)
    try:
        return await _release(call, args, ended)
    except Exception as e:
        if args.end_approval:
            e.add_note(APPROVAL_ENDED)
        raise


async def _release(
    call: CallContext, args: ReleaseArgs, approval_ended: bool
) -> ReleaseResult:
    app = call.app
    assert app.leases is not None
    units = list(args.instruments)
    _known(app, units)
    me = call.session.public_id

    def mine(entries: list[dict]) -> set[str]:
        return {
            e["unit"]
            for e in entries
            if e["holder_id"] == me and e["until_epoch"] is not None
        }

    before = await app.lease_call(app.leases.snapshot)
    await app.lease_call(app.leases.release, units, call.session.token)
    await anyio.to_thread.run_sync(app.request_hand_backs, units)
    after = await app.lease_call(app.leases.snapshot)
    return ReleaseResult(
        released=sorted((mine(before) - mine(after)) & set(units)),
        leases=[LeaseInfo.model_validate(e) for e in after if e["unit"] in units],
        approval_ended=approval_ended,
    )


# bench_reclaim


def _withdraw_takeovers(
    app: App,
    cleared: list[str],
    since: dict[str, object],
    session: str,
    seen: dict[str, int],
) -> list[str]:
    """For each unit reclaimed: its worker's ``reclaimed`` with the takeover count
    read before the save (``seen``), which withdraws the notice unless a takeover
    was recorded since (then ``_ended_by_the_save`` decides), then the audit event.
    The reclaim is saved and stands whatever happens here: returns a note for each
    step that failed, and for each notice kept."""
    assert app.journal is not None
    notes = []
    for unit in cleared:
        saved = f"the reclaim of {unit} is saved, but"
        try:
            worker = app.workers[unit]
            if not worker.reclaimed(seen[unit]) and not _ended_by_the_save(
                app, worker, unit
            ):
                notes.append(
                    f"{saved} a takeover of {unit} was recorded while it was"
                    " reclaimed, so that takeover's notice stands; bench_status shows"
                    f" whether {unit} is taken back"
                )
        except Exception:
            log.exception("bench_reclaim: %s's worker couldn't take the reclaim", unit)
            notes.append(
                f"{saved} its takeover notice wasn't withdrawn: {INTERNAL_ERROR}"
            )
        try:
            app.journal.event(
                "reclaimed", unit, {"since_epoch": since.get(unit)}, session=session
            )
        except JournalError as e:
            notes.append(f"{saved} the audit log couldn't record it: {e}")
        except Exception:
            log.exception("bench_reclaim: couldn't journal the reclaim of %s", unit)
            notes.append(f"{saved} the audit log couldn't record it: {INTERNAL_ERROR}")
    return notes


def _ended_by_the_save(app: App, worker: InstrumentWorker, unit: str) -> bool:
    """A takeover was recorded after bench_reclaim read the count. If the leases
    record none now, it came before the save, which ended it too: withdraw its
    notice, and return True (backlog 1's review: a notice nothing could withdraw
    said writes were refused). Otherwise the takeover stands, and so does its
    notice. The count is read before the leases: a takeover records its lease
    before its notice, so one recorded after this lease read moves the count, and
    ``reclaimed`` then keeps its notice."""
    assert app.leases is not None
    count = worker.takeovers()
    if app.leases.taken_back(unit) is not None:
        return False
    return worker.reclaimed(count)


async def _bench_reclaim(call: CallContext, args: ReclaimArgs) -> ReclaimResult:
    app = call.app
    assert app.leases is not None
    units = list(args.instruments)
    _known(app, units)
    leases = app.leases
    # When each takeover began, for the audit event: read before the reclaim, which
    # ends the record. A takeover keeps its first time, so a read just before is it.
    before = await app.lease_call(leases.taken_back_snapshot)
    # Each worker's takeover count, read before the save: a takeover recorded after
    # it keeps its notice (``reclaimed``; backlog 1, final review F11).
    seen = {unit: app.workers[unit].takeovers() for unit in units}
    try:
        cleared = await app.lease_call(leases.reclaim, units)
    except OSError as e:
        raise ToolError(
            f"the reclaim couldn't be saved ({e.strerror or e}), so nothing was"
            " reclaimed",
            next_step="check the state directory's disk and permissions",
        ) from e
    since = {
        unit: before[unit].get("since_epoch") for unit in cleared if unit in before
    }
    notes = []
    if cleared:
        with anyio.CancelScope(shield=True):  # the reclaim is saved: finish it
            notes = await anyio.to_thread.run_sync(
                _withdraw_takeovers, app, cleared, since, call.session.token, seen
            )
    return ReclaimResult(
        reclaimed=cleared,
        not_taken_back=[unit for unit in units if unit not in cleared],
        notes=notes,
    )


# bench_safe


def _safe_sequence(driver: Any) -> Callable[[SequenceContext], SafeReport]:
    """bench_safe's sequence on one unit: emergency_off where the worker delegated
    identity (a quarantined or wedged unit: clear, identify, then off), else
    make_safe (ruling R1). If the link fails after it, its report says so."""

    def turn_off(ctx: SequenceContext) -> SafeReport:
        if ctx.identity_delegated:
            report = driver.emergency_off(ctx)
        else:
            report = driver.make_safe(ctx)
        ctx.if_link_fails(lambda: stopped_answering(report, ctx))
        return report

    return turn_off


def _completed(app: App, name: str, report: SafeReport) -> SafeReport:
    """The driver's report, with every output the unit has: one it left out is
    unknown."""
    outputs = dict(report.outputs)
    details = dict(report.details)
    for channel in output_names(app, name):
        if channel not in outputs:
            outputs[channel] = "unknown"
            details[channel] = "unknown: the driver's report didn't include it"
    return report.model_copy(
        update={"unit": name, "outputs": outputs, "details": details}
    )


def _unreached(app: App, name: str, error: BaseException | None) -> SafeReport:
    """A unit bench_safe couldn't turn off or check: every output unknown, with the
    error, and for a transport fault its report (Design 13). ``error`` is None for an
    unexpected failure, whose text isn't shown."""
    snapshot = app.workers[name].state.snapshot
    what = (
        INTERNAL_ERROR
        if error is None
        else (
            (
                "\n".join(error.lines(instrument=app.drivers[name].instrument_label))
                if isinstance(error, ToolError)
                else str(error)
            )
            or type(error).__name__
        )
    )
    first = what.splitlines()[0]
    outputs: dict[str, OutputState] = {
        channel: "unknown" for channel in output_names(app, name, snapshot)
    }
    details = {
        channel: f"Unknown. Beamfind could not confirm that {name} {channel} is off. {first}"
        for channel in outputs
    }
    details["error"] = what
    notes: list[str] = []
    errors: list[str] = []
    fault = getattr(error, "fault", None)
    if isinstance(fault, TransportFault):
        details["device node"] = fault.node or "unknown"
        details["USB path"] = fault.usb_path or "unknown"
        details["hub"] = fault.hub or "unknown"
        details["command in flight"] = fault.command or "none"
        details["recovery"] = fault.tried
        details["kernel log"] = (
            "\n".join(fault.kernel_lines) or "no lines about the device or its hub"
        )
        details["next step"] = fault.next_step
    elif isinstance(error, ToolError) and error.next_step:
        details["next step"] = error.next_step
    else:
        worker = app.workers[name]
        details["next step"] = worker.next_step(worker.state.health)
    if error is not None:
        shown = set(fault.lines()) if isinstance(fault, TransportFault) else set()
        notes = [str(n) for n in getattr(error, "__notes__", ()) if str(n) not in shown]
    if isinstance(error, ToolError):
        errors = list(error.errors)
    cannot_switch: list[str] = []
    driver = app.drivers[name]
    # Fixed outputs stay live however the others stand, and the panel is the way to
    # stop what bench_safe couldn't reach.
    try:
        cannot_switch = list(driver.fixed_outputs().values())
        stop = driver.panel_stop()
    except Exception:
        log.exception("%s: couldn't list its fixed outputs", name)
    else:
        if stop and not any(stop in note for note in notes):
            notes.append(f"If {name}'s output may be on: {stop}")
    return SafeReport(
        unit=name,
        outputs=outputs,
        details=details,
        cannot_switch=cannot_switch,
        errors=errors,
        notes=notes,
    )


async def _turn_off(app: App, name: str, authority: Authority) -> SafeReport:
    """One unit's bench_safe; never raises but a cancellation."""
    try:
        report = await app.workers[name].submit(
            _safe_sequence(app.drivers[name]),
            label="bench_safe",
            authority=authority,
            writes=True,
            deadline_s=SAFE_S,
            priority=Priority.SAFE,
            allow_unhealthy=True,
        )
    except REPORTED as e:
        return _unreached(app, name, e)
    except Exception:
        log.exception("%s: bench_safe failed", name)
        return _unreached(app, name, None)
    if not isinstance(report, SafeReport):
        log.error(
            "%s: bench_safe's sequence returned a %s, not a SafeReport",
            name,
            type(report).__name__,
        )
        return _unreached(app, name, None)
    return _completed(app, name, report)


def _record_safe(
    journal: Journal, session: str | None, reports: dict[str, SafeReport]
) -> list[str]:
    """One audit event per unit; returns what couldn't be recorded."""
    problems = []
    for name, report in reports.items():
        try:
            journal.event(
                "safe",
                name,
                {
                    "outputs": report.outputs,
                    "all_off": _all_off(report),
                    "errors": report.errors,
                },
                session=session,
            )
        except JournalError as e:
            problems.append(f"the audit log couldn't record bench_safe on {name}: {e}")
    return problems


def _all_off(report: SafeReport) -> bool:
    return bool(report.outputs) and all(
        state == "off" for state in report.outputs.values()
    )


def _stop_said(app: App, reports: dict[str, SafeReport]) -> tuple[list[str], str]:
    """The instruments that a stop didn't reach, and its result in words."""
    silent, found = [], {"on": "", "unknown": ""}
    unreached = ""
    for name in sorted(reports):
        outputs = reports[name].outputs
        state = app.workers[name].state
        if state.gone and not _all_off(reports[name]):
            silent.append(name)
            unused = app.drivers[name].unused_outputs(state.snapshot)
            lost = [o for o, live in outputs.items() if live != "off"]
            lost = [o for o in lost if o not in unused] or lost
            verb = "is" if len(lost) == 1 else "are"
            if state.no_answer_at is None and not state.silent:
                # Its port is another program's, say. Its error says so.
                why = reports[name].details.get("error", "").partition("\n")[0]
                unreached += (
                    f" Beamfind could not confirm that {name} {listed(lost)} {verb} off."
                    f" {why}"
                ).rstrip()
                continue
            was = was_on(app.workers[name])[1]
            unreached += f" {name} didn't answer: {listed(lost)} {verb} unknown.{was}"
            continue
        for live in found:
            if names := [o for o, now in outputs.items() if now == live]:
                verb = "is" if len(names) == 1 else "are"
                found[live] += f" {name}: {listed(names)} {verb} {live}."
    said = found["on"] + found["unknown"]
    if not said and len(silent) < len(reports):
        said = " Every output Beamfind could reach read off."
    return silent, (said + unreached).strip()


async def _bench_safe(call: CallContext, args: NoArgs) -> BenchSafeResult:
    authority = Authority(call.session.token, call.session.label, "safe")
    return await stop_everything(call.app, authority)


async def stop_everything(app: App, authority: Authority) -> BenchSafeResult:
    """``bench_safe``, for a session or for the door (``DOOR``)."""
    assert app.journal is not None
    notes: list[str] = []
    # Every unit's epoch moves at once, first: before a grant ends, so an armed call
    # that passed its last grant check is refused at its commit point all the same,
    # and before any item is submitted, so a call submitted to any unit before
    # bench_safe began is refused at its commit (Sol's re-review of Task 8).
    app.begin_safe()
    try:
        app.arming.revoke_all("bench_safe")
    except Exception:
        log.exception("bench_safe: couldn't end the arming grants")
        notes.append(
            f"the arming grants couldn't be ended: {INTERNAL_ERROR}; bench_status"
            " shows any still in force"
        )
    names = [name for name in sorted(app.workers) if app.drivers[name].output_bearing]
    reports: dict[str, SafeReport] = {}

    async def turn_off(name: str) -> None:
        over = app.drivers[name].stop_asked(output_names(app, name))
        report = reports[name] = await _turn_off(app, name, authority)
        report.notes[:0] = over(report.to_go_on_with(report.outputs))

    journal = app.journal
    with anyio.CancelScope(shield=True):  # turning off goes on if the caller leaves
        async with anyio.create_task_group() as tg:
            for name in names:
                tg.start_soon(turn_off, name)
        try:
            notes += await anyio.to_thread.run_sync(
                _record_safe, journal, authority.session, reports
            )
        except Exception:
            log.exception("bench_safe: couldn't record it in the audit log")
            notes.append(f"the audit log couldn't record bench_safe: {INTERNAL_ERROR}")
    units = {name: reports[name] for name in names}
    if not units:
        # Nothing was turned off or read, so nothing says "all off".
        notes.append(NO_OUTPUTS)
    all_off = bool(units) and all(_all_off(report) for report in units.values())
    not_reached, said = _stop_said(app, units)
    # One that a stop skips can have an output of its own, such as a scope's generator.
    for name in sorted(app.workers.keys() - units.keys()):
        if fixed := list(app.drivers[name].fixed_outputs().values()):
            units[name] = SafeReport(unit=name, outputs={}, cannot_switch=fixed)
    return BenchSafeResult(
        all_off=all_off,
        said=said,
        not_reached=not_reached,
        units=units,
        notes=notes,
    )


# bench_arm


def _envelope_problems(
    app: App,
    envelope: dict[str, dict[str, ChannelLimit | LevelRange]],
    minutes: float | str,
    taken_back: dict[str, dict],
) -> list[str]:
    """Everything in the request the bench file doesn't allow, each channel's
    values bounded by its limits as the unit's driver resolves them (``ceilings``:
    a "none" is the channel's rating), and each unit in it the user took back
    (``taken_back``, the lease manager's snapshot). Each channel's entry must be
    the kind its driver resolves: volts and amps for a supply, a signed range for
    a generator, inside its signed limits, bounds included. With no clock that
    counts time asleep, nothing is granted at all."""
    problems = []
    if not app.arming.counts_sleep:
        problems.append(NO_SLEEP_CLOCK)
    try:
        length_s(minutes)
    except ValueError as e:
        problems.append(str(e))
    if not envelope:
        problems.append("the envelope must name at least one instrument")
    for unit, channels in envelope.items():
        config = app.config.units.get(unit)
        if config is None:
            problems.append(
                f"{_shown(unit)} isn't in the bench file. The instruments are"
                f" {', '.join(sorted(app.config.units)) or 'none'}"
            )
            continue
        if not (app.drivers[unit].output_bearing and app.drivers[unit].turns_on):
            problems.append(f"{unit} has no outputs to arm")
            continue
        if unit in taken_back:
            problems.append(_taken_back_problem(unit, taken_back[unit]))
        if not channels:
            problems.append(f"name at least one channel of {unit}")
            continue
        driver = app.drivers[unit]
        for channel, limit in channels.items():
            if channel not in config.limits:
                problems.append(
                    f"{unit} has no channel {_shown(channel)} (its channels are"
                    f" {', '.join(sorted(config.limits))})"
                )
                continue
            try:
                bench = driver.ceilings(channel)
            except NotImplementedError:
                problems.append(
                    f"{unit} {channel}: the {driver.model} driver resolves no limits"
                )
                continue
            if isinstance(bench, LevelRange) or isinstance(limit, LevelRange):
                problem = _range_entry_problem(limit, bench)
                if problem is not None:
                    problems.append(
                        f"{problem}. Requested {unit} {' '.join(driver.limit_lines(ranges={channel: limit}))}."
                        f" Bench limits for {unit} {' '.join(driver.limit_lines(ranges={channel: bench}))}."
                        " Choose a range inside these limits."
                        if isinstance(limit, LevelRange)
                        and isinstance(bench, LevelRange)
                        else f"{unit} {channel}: {problem}"
                    )
                continue
            for field, symbol in _FIELDS:
                wanted, most = getattr(limit, field), getattr(bench, field)
                if not wanted <= most:
                    problems.append(
                        f"{unit} {channel}: {wanted:g} {symbol} is above the bench"
                        f" file's limit of {most:g} {symbol}"
                    )
    return problems


def _range_entry_problem(
    limit: ChannelLimit | LevelRange, bench: ChannelLimit | LevelRange
) -> str | None:
    """Why a grant's entry for a channel doesn't fit the channel's limits in force
    (``bench``) when either is a signed range: the wrong kind for the instrument,
    or a range outside the signed limits."""
    if not isinstance(bench, LevelRange):
        return (
            "its limits are volts and amps, so give the most volts and amps, not high"
            " and low"
        )
    if not isinstance(limit, LevelRange):
        return (
            "a generator is armed with a signed range: give high and low in volts at"
            " its declared load, not volts and amps"
        )
    return outside_limits(limit, bench)


def _notes_problem(
    app: App,
    envelope: dict[str, dict[str, ChannelLimit | LevelRange]],
    notes: list[str] | None,
) -> str | None:
    """Why ``notes`` aren't the grant's notes, or None. Each instrument's driver
    gives its lines for its part of the envelope (``grant_notes``); the given notes must
    be exactly those, each instrument's together and in their own order, the instruments
    in any order, compared after NFKC with a minus sign read as a hyphen. A grant whose
    drivers give none needs none, and one that can't use such a grant says why. Run once
    the envelope has no other problem."""
    try:
        each = [app.drivers[u].grant_notes(envelope[u]) for u in sorted(envelope)]
    except ToolError as error:
        return error.what.rstrip(".")
    # The instruments in the order the notes begin them: one they don't begin comes last.
    given = [normalize_checked_text(line) for line in notes or []]
    begun = {line: at for at, line in reversed(list(enumerate(given)))}
    blocks = [lines for lines in each if lines]
    blocks.sort(key=lambda b: begun.get(normalize_checked_text(b[0]), len(given)))
    expected = [line for lines in blocks for line in lines]
    mismatch = (
        "Copy grant_notes from the instrument's preview. The user must see these"
        f" lines in this order in the prompt: {json.dumps(expected, ensure_ascii=False)}"
        if expected
        else "this grant needs no notes: leave notes out"
    )
    return checked_text_problem(notes or [], expected, mismatch=mismatch)


def _shown_ranges(
    app: App, envelope: dict[str, dict[str, ChannelLimit | LevelRange]]
) -> dict[str, list[str]]:
    """Each instrument's lines for its signed range in the envelope, as shown
    everywhere (``limit_lines``); none for an instrument armed with volts and
    amps."""
    shown = {}
    for unit in sorted(envelope):
        channels = envelope[unit]
        if all(isinstance(limit, LevelRange) for limit in channels.values()):
            lines = app.drivers[unit].limit_lines(ranges=channels)
            if lines:
                shown[unit] = [f"{unit} {line}" for line in lines]
    return shown


def _taken_back_problem(unit: str, record: dict) -> str:
    """bench_arm's problem with a unit taken back, saying why from its takeover's
    record: its panel, or the lease file set aside (final review F14)."""
    if record.get("detail") == UNUSABLE_FILE:
        why = f"it is treated as taken back, as {UNUSABLE_FILE_CAUSE}"
    else:
        why = "the user took its panel back"
    return f"{unit}: {why}; bench_reclaim, which the user approves, comes first"


ENDED = "this session's earlier grant, if it had one, has ended"


def _arm_refused(app: App) -> Callable[[SessionInfo, dict], str]:
    """bench_arm's ``on_invalid``: the user approved the call in Claude Code's prompt
    before the server's argument validation refused it, so it still ends the
    session's earlier grant (ruling R41)."""

    def end_the_earlier_grant(session: SessionInfo, arguments: dict) -> str:
        app.arming.revoke_session(session.token)
        return f"Nothing was granted, and {ENDED}"

    return end_the_earlier_grant


def _connection_notes(app: App, units: Iterable[str]) -> list[str]:
    """Each unit's notes pending for its connection's first result, which this takes,
    labelled with the unit as bench_status labels them (``_labelled``). Taken only
    as the result or error that carries them is handed to the caller, with nothing
    between that can fail or wait: notes taken and never shown are lost."""
    return _labelled(
        (unit, note)
        for unit in sorted(units)
        for note in app.workers[unit].take_connection_notes()
    )


def _notes_first[E: BaseException](error: E, notes: list[str]) -> E:
    """``error`` with ``notes`` ahead of any it carries, as the worker puts a
    connection's notes first."""
    if notes:
        error.__notes__ = [*notes, *getattr(error, "__notes__", ())]
    return error


def _unidentified(
    app: App, envelope: dict[str, dict[str, ChannelLimit | LevelRange]]
) -> ToolError | None:
    """Why an instrument in the envelope has no limits in numbers yet, or None: a
    load's can depend on its model, which isn't known until it has been identified."""
    for unit, channels in envelope.items():
        config = app.config.units.get(unit)
        for channel in channels if config is not None else ():
            if channel not in config.limits:
                continue
            try:
                app.drivers[unit].ceilings(channel)
            except Exception as error:  # noqa: BLE001 - _envelope_problems meets it again
                if isinstance(error, ToolError):
                    return error
    return None


async def _bench_arm(call: CallContext, args: ArmArgs) -> ArmResult:
    app = call.app
    session = call.session
    # Before anything ends: this says nothing about the grant the user approved.
    if error := _unidentified(app, args.envelope):
        stands = (
            "this session's earlier grant still stands"
            if app.arming.active(session.token) is not None
            else "this session has no grant in force"
        )
        raise Refused(
            f"bench_arm refused: {error.what} Next step: {error.next_step}. Nothing"
            f" was granted or ended, and {stands}"
        )
    # Asking for a grant ends the one before, whatever happens next (ruling R41).
    app.arming.revoke_session(session.token)
    # Then, before any wait: the epochs the grant is made against, read before the
    # takeover check. A bench_safe, the session ending or a newer bench_arm while
    # this one identifies its units refuses it (Superseded), so a grant approved
    # before an emergency stop never takes effect after it, and an older request
    # never replaces a newer one. So does a takeover of one of its units recorded
    # after this read, even one reclaimed since (backlog 1; final review F9): a
    # takeover the check below misses moved its unit's epoch after this read.
    since = app.arming.epochs(session.token)
    assert app.leases is not None
    taken_back = await app.lease_call(app.leases.taken_back_snapshot)
    # A lower that publishes after this read either invalidates this check
    # or finds the new grant under the same arming lock and ends it.
    revisions = {unit: app.limits_revision.get(unit) for unit in args.envelope}
    problems = _envelope_problems(app, args.envelope, args.minutes, taken_back)
    if not problems:
        # Armed calls are never prompted, so what a generator's or a load's grant
        # means is in its notes, which the user sees in this call's prompt.
        problem = _notes_problem(app, args.envelope, args.notes)
        if problem is not None:
            problems.append(problem)
    shown = {} if problems else _shown_ranges(app, args.envelope)
    if problems:
        raise Refused(
            f"bench_arm refused: {'; '.join(problems)}. Nothing was granted, and"
            f" {ENDED}"
        )
    generations: dict[str, int] = {}
    for unit in sorted(args.envelope):
        try:
            generations[unit] = await app.workers[unit].ensure_identified()
        except Exception as e:
            if _reported(e) and not isinstance(e, Cancelled):
                # The caller is shown this error with its notes, so the earlier
                # units' pending notes go with it. Any other error reaches the
                # caller without them, so they stay pending for the next call.
                _notes_first(e, _connection_notes(app, generations))
            e.add_note(
                f"bench_arm: {unit} wasn't identified, so nothing was granted; {ENDED}"
            )
            raise
        if app.workers[unit].unconfirmed:  # known now, and nothing more is asked of it
            refused = Refused(
                f"bench_arm refused: {NO_GRANT.format(unit)}. Nothing was granted, and"
                f" {ENDED}"
            )
            raise _notes_first(refused, _connection_notes(app, generations))
    if call.authority.waited() >= APPROVED_WAIT_S:
        # As the worker refuses an approved call: an armed call could follow at once.
        refused = Refused(
            f"bench_arm waited over {APPROVED_WAIT_S:g} s while identifying"
            f" {listed(sorted(generations))}, so it granted nothing. This session's"
            " grant from before the call, if it had one, has ended."
            " If it's still wanted, call it again: it asks the user by itself"
        )
        raise _notes_first(refused, _connection_notes(app, generations))
    # The notes pending for each unit's connection's first result (the 2220/2230
    # design, §11): an identify item's result is only a generation, so the worker
    # leaves them pending, and this call's result or refusal carries them. Each is
    # taken only as it is handed over (``_connection_notes``), so a failure the
    # server doesn't report, or a cancelled call, leaves them pending.
    try:
        grant = app.arming.grant(
            session.token,
            args.label,
            args.envelope,
            args.minutes,
            generations,
            since=since,
            still=lambda: all(
                app.limits_revision.get(unit) == revision
                for unit, revision in revisions.items()
            ),
            shown=shown,
        )
    except Superseded as e:
        if e.taken_back or e.lost:
            # A takeover or a loss alone: the session's epoch hadn't moved since this
            # request read it, just after its own revoke_session above, so no newer
            # bench_arm of the session began (each starts with one) and none of its
            # grants was made since. The earlier grant has ended (backlog 1's
            # review, Opus Minor 2).
            refused = Refused(f"bench_arm refused: {e}, and {ENDED}")
        else:
            # Not "the earlier grant has ended": a newer bench_arm's may stand.
            refused = Refused(f"bench_arm refused: {e}")
        raise _notes_first(refused, _connection_notes(app, generations)) from e
    except (ValueError, TypeError) as e:
        refused = Refused(f"bench_arm refused: {e}. Nothing was granted, and {ENDED}")
        raise _notes_first(refused, _connection_notes(app, generations)) from e
    # Nothing awaits from here to the return (final review F10): a cancellation
    # can't land between the grant and the result that carries its ID. A takeover
    # recorded after the grant ends it in on_taken_back.
    left = grant.expires_monotonic - app.monotonic()
    seconds_left = None if left == math.inf else left
    # Public fields only: the Grant itself holds the session's token.
    result = ArmResult(
        grant_id=grant.id,
        label=grant.label,
        envelope=grant.envelope,
        generations=dict(grant.generations),
        minutes=args.minutes,
        seconds_left=seconds_left,
        expires_at=None if seconds_left is None else app.wall() + seconds_left,
        shown=grant.shown,
    )
    result.notes[:0] = _connection_notes(app, generations)
    return result


# bench_armed_call


def _armable(app: App, spec: ToolSpec) -> bool:
    """A unit's armable tool (``ToolSpec.armable``: a typed ENERGIZE tool that
    doesn't opt out), on an output-bearing unit: never a built-in tool
    (command_live, bench_arm), a DESTRUCTIVE one, one that doesn't energize, or
    one declared ``armable=False``, such as a raise of the unit's limits."""
    if spec.unit is None or not spec.armable:
        return False
    driver = app.drivers.get(spec.unit)
    return driver is not None and driver.output_bearing


def _armed_spec(app: App, tool: str) -> ToolSpec:
    spec = app.registry.get(tool) if isinstance(tool, str) else None
    runs = (
        listed([s.name for s in app.registry.specs() if _armable(app, s)])
        or "none on this bench"
    )
    if spec is None:
        raise Refused(
            f"there is no tool {_shown(tool)}. The instrument tools that can run"
            f" under a grant are {runs}."
        )
    if spec.effect is Effect.DESTRUCTIVE:
        raise Refused(
            f"{spec.name} is DESTRUCTIVE: an arming grant never covers it; call it"
            " directly for approval. The instrument tools that can run under a"
            f" grant are {runs}."
        )
    if not _armable(app, spec):
        if (
            spec.unit is not None
            and spec.effect is Effect.ENERGIZE
            and not spec.armable
        ):
            # Declared armable=False, such as a raise of the unit's limits.
            raise Refused(
                f"{spec.name} is never run under an arming grant: call it directly,"
                " and the user approves each call. bench_armed_call runs only"
                f" {runs}"
            )
        raise Refused(
            f"{spec.name} cannot run under an arming grant. Call it directly."
            f" bench_armed_call runs only {runs}."
        )
    return spec


def _armed_targets(app: App) -> Callable[[BaseModel], list[str]]:
    """The unit bench_armed_call writes, for the server's lease check: its tool's
    unit, from the registry, never from the arguments' text."""

    def targets(args: BaseModel) -> list[str]:
        tool = getattr(args, "tool", None)
        spec = app.registry.get(tool) if isinstance(tool, str) else None
        if spec is None or not _armable(app, spec):
            return []
        assert spec.unit is not None
        return [spec.unit]

    return targets


async def _bench_armed_call(call: CallContext, args: ArmedCallArgs) -> ArmedCallResult:
    app = call.app
    spec = _armed_spec(app, args.tool)
    try:
        inner_args = spec.input_model.model_validate(args.arguments)
    except ValidationError as e:
        raise Refused(f"{spec.name}: invalid arguments: {_problems(e)}") from None
    if getattr(inner_args, "timer_s", 0) in (None, NO_TIMER):
        # Fix round 2 (Sol 1): before the tool runs, so nothing reaches the unit.
        raise Refused(f"{spec.name}: {NO_TIMER_UNDER_GRANT}")
    if app.workers[spec.unit].unconfirmed:
        raise Refused(NO_GRANT.format(spec.unit))
    session = call.session
    grant = app.arming.active(session.token)
    if grant is None:
        ended = app.arming.ended(session.token)
        why = (
            "none was asked for, or it expired, was replaced or ended"
            if ended is None
            else f"the approval ended because {ended}"
        )
        raise Refused(
            f"this session has no arming grant in force ({why}): bench_arm asks the"
            f" user for one, or call {spec.name} directly and the user approves it"
        )
    if spec.unit not in grant.envelope:
        raise Refused(
            f"{spec.unit} isn't in this session's arming grant {grant.id}, which"
            f" covers {listed(sorted(grant.envelope))}. Request a grant including"
            f" {spec.unit} with bench_arm or call {spec.name} directly for approval."
        )
    # The server's Authority, so the epochs it recorded on receipt go with the call.
    authority = dataclasses.replace(
        call.authority,
        session=session.token,
        label=session.label,
        route="arming",
        grant_id=grant.id,
        grant_shown=tuple(grant.shown.get(spec.unit, ())),
    )
    result = await spec.handler(
        dataclasses.replace(call, authority=authority), inner_args
    )
    tool = spec.name.removeprefix(f"{spec.unit}_")
    app.kept.offer(spec.unit, tool, result, reads=spec.reads)
    return ArmedCallResult(
        tool=spec.name, grant_id=grant.id, result=result.model_dump(mode="json")
    )


# The specs


def _nothing(args: BaseModel) -> list[str]:
    return []


def bench_tool_specs(app: App) -> list[ToolSpec]:
    """The bench tools, for ``app``'s registry."""

    def spec(
        name: str,
        title: str,
        description: str,
        handler: Callable,
        input_model: type[BaseModel],
        output_model: type[ToolResult],
        effect: Effect,
        *,
        always_load: bool = False,
        targets: Callable[[BaseModel], list[str]] = _nothing,
        on_invalid: Callable[[SessionInfo, dict], str | None] | None = None,
    ) -> ToolSpec:
        return ToolSpec(
            name=name,
            title=title,
            description=description,
            input_model=input_model,
            output_model=output_model,
            effect=effect,
            read_only=effect is Effect.PASSIVE,
            always_load=always_load,
            handler=handler,
            unit=None,
            targets=targets,
            on_invalid=on_invalid,
        )

    return [
        spec(
            "bench_status",
            "Bench status",
            "Read the last reported bench state, even while instruments are busy."
            " For each instrument, check its connection,"
            " health (ok, absent, initializing, quarantined, wedged) and why, the call"
            " running and how many are queued, its last snapshot and when it was read,"
            " each output on, off, last_read_on, last_read_off or unknown. last_read_off"
            " isn't off, nor last_read_on on: the panel could be used after that reading"
            " at observed_at. During a"
            " takeover every output is unknown. Use the instrument's status tool for"
            " fresh readings. Also shows outputs last found on that this"
            " service didn't turn on, its notices and lease, and its remote mode as"
            " last left or found: local; held (left in remote while a session holds"
            " it); taken_back (the user took the panel back: writes are refused until"
            " bench_reclaim); or unknown (after a fault, or where only the instrument's own"
            " key ends remote). A press of the instrument's local key shows at its next call. Also every lease and"
            " arming grant, unfinished operations (an intent with no outcome, also"
            " from before a restart; nothing is replayed), and the newest operations,"
            " with this session's own newest. If a call whose answer was lost isn't"
            " there, ask with details=true, which gives more operations and the last"
            " approval of each tool."
            " Sessions are shown by public ID and label.",
            _bench_status,
            StatusArgs,
            BenchStatus,
            Effect.PASSIVE,
            always_load=True,
        ),
        spec(
            "bench_log",
            "Audit log",
            "Show recent commands and events for the bench instruments."
            " The newest audit records appear oldest first. They include every command"
            " with its session's public ID, reply and errors, and events"
            " such as calls refused or cancelled before their point of no return,"
            f" health changes and bench_safe. limit is 1 to {LOG_MAX}.",
            _bench_log,
            LogArgs,
            LogResult,
            Effect.PASSIVE,
        ),
        spec(
            "bench_reserve",
            "Reserve instruments",
            "Reserve the named instruments for this session for 1 to 240 minutes."
            " The reservation covers all or none of them. Other sessions can read"
            " them but can't change them between your calls."
            " label names you to other sessions and purpose says why."
            " Refused if another session holds any of them. Call it before"
            " multi-step work. If a Keithley 2220/2230 supply starts in local mode,"
            " a reservation and reads leave it there. The session's first write"
            " keeps it in remote while held. bench_release gives the instruments back.",
            _bench_reserve,
            ReserveArgs,
            ReserveResult,
            Effect.CONFIGURE,
        ),
        spec(
            "bench_release",
            "Release instruments",
            "Give up this session's hold on the named instruments so other sessions can use them."
            " This includes reservations and automatic holds after writes."
            " Other sessions keep their holds."
            " It turns no output off. An approval from bench_arm stays, so release"
            " freely between tests. When the whole test is over, or before the user"
            " rewires, set end_approval: it ends this session's whole approval, even"
            " if the release itself is refused. Another session's approval stays. A"
            " call already under way can still finish, within the bounds and with the"
            " timer that the user approved, so check that everything reads off.",
            _bench_release,
            ReleaseArgs,
            ReleaseResult,
            Effect.CONFIGURE,
            on_invalid=_release_refused(app),
        ),
        spec(
            "bench_reclaim",
            "Give Beamfind control of instruments again",
            "Let Beamfind control the named instruments again."
            " A panel takeover blocks reservations and changes until the user"
            " approves bench_reclaim in Claude Code. Name each instrument once."
            " Call this only when the user wants to give back control. This sends"
            " nothing to the instruments and reserves nothing. On a Keithley"
            " supply the next write takes remote control and checks voltage caps"
            " first. Beamfind installs a cap only where the bench file asks for"
            " one. The result lists instruments reclaimed and those the user"
            " hadn't taken back.",
            _bench_reclaim,
            ReclaimArgs,
            ReclaimResult,
            Effect.ENERGIZE,
        ),
        spec(
            "bench_safe",
            "Request a stop on all switchable outputs",
            "Ask every instrument with switchable outputs to turn them all off at once."
            " This bypasses every lease."
            " Check each reading and cannot_switch. Treat Trigger Out as live."
            " This skips the meter and jumps the queues without asking."
            " It doesn't move a relay switch's relays."
            " It tries to clear"
            " quarantined or wedged instruments first. If an instrument stops"
            " answering, Beamfind may retry once on the emergency route, only"
            " if time remains and the call isn't already on that route."
            " It checks each instrument separately so one failure doesn't stop"
            " the others. It ends every arming grant. At its commit check, each"
            " worker refuses instrument writes from calls received before the stop."
            " Reports each switchable output as off, on or unknown, with the readings behind"
            " it. Unknown is never reported as off. Check every reported output."
            " Call it before any status check if something may be on and may do harm, or the"
            " user says stop, also after a turn-on with no clear answer.",
            _bench_safe,
            NoArgs,
            BenchSafeResult,
            Effect.CONFIGURE,
        ),
        spec(
            "bench_arm",
            "Approve repeated output changes without further prompts",
            "Let this session turn on or change supply or generator outputs or a load's input"
            " without asking again."
            " Approval covers only the channels and limits shown, until the session"
            " ends or for 1 to 60 minutes. Before a test, ask once for everything it"
            " will turn on, while the user is there."
            " For a generator, approve the low and high voltages"
            " at the declared load. For a supply or a load, approve maximum volts"
            " and amps. For a generator or a load, copy the grant notes from its"
            " preview. Stay within the bench limits. This session can then use"
            " bench_armed_call within those bounds without another prompt."
            ' Each armed call needs a timer_s of its own ("none" is refused). With a'
            " time limit, the grant allows timer_s up to the number of seconds it has"
            " left, and its time keeps running while the lab machine sleeps."
            " A new bench_arm ends this session's grant first, even"
            " if refused, unless a load hasn't been identified yet."
            " The grant also ends on expiry, bench_safe, bench_release with"
            " end_approval, session end or service restart, when a covered instrument"
            " reconnects, and when a call or a timer finds that one can't be reached or"
            " was set aside after a fault."
            " Returns the grant ID and expiry.",
            _bench_arm,
            ArmArgs,
            ArmResult,
            Effect.ENERGIZE,
            on_invalid=_arm_refused(app),
        ),
        spec(
            "bench_armed_call",
            "Use an existing approval to change an output",
            "Turn on or change a supply or generator output, or turn on a load's input,"
            " within this session's approved limits."
            " This runs an approved tool without another prompt."
            " Use the tool's own arguments, for example with supply_output_on or"
            " load_input_on, or supply_set_live to change a live channel. The grant must be active"
            " and cover the instrument. Only eligible tools can run this way."
            " For a generator the entire approved range must fit the grant at the"
            " same load. For a supply Beamfind checks the larger of each value"
            " requested and the value the supply will hold. For a load the shutoff"
            " settings must fit the grant. One that shut itself off is refused until the"
            " user switches it off and on at its power switch. Beamfind checks the"
            " grant again before sending the change. timer_s must then fit any time"
            ' the grant has left ("none" is refused). Returns the tool name,'
            " grant ID and the tool's own result.",
            _bench_armed_call,
            ArmedCallArgs,
            ArmedCallResult,
            Effect.CONFIGURE,
            targets=_armed_targets(app),
        ),
    ]
