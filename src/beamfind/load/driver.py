"""The load class: its tools, its limits, remote control and everything that turns
its input off. Families translate commands and replies (``hooks``)."""

import json
import logging
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import asdict, dataclass
from functools import partial
from math import floor, inf, isfinite
from pathlib import Path
from types import MappingProxyType
from typing import ClassVar, Literal, NoReturn

from beamfind.approval_text import checked_text_problem
from beamfind.arming import NO_TIMER_UNDER_GRANT, LevelRange
from beamfind.catalog.scpi import ParsedCommand
from beamfind.config import ChannelLimit, ConfigError, UnitConfig
from beamfind.cover import Cover, CoverBook
from beamfind.effects import Effect
from beamfind.instruments.base import (
    CallContext,
    Driver,
    Identity,
    OutputState,
    SafeReport,
    ToolError,
    check_hooks,
    check_kept,
    equipment_class,
    own_methods,
    tool,
    tool_effects,
)
from beamfind.journal import Journal
from beamfind.limit_changes import (
    CheckedRaise,
    FailedRaise,
    Policies,
    complete_policies,
    lower_limits,
    lower_policies,
    raise_limits,
    settled,
)
from beamfind.limits import ChannelPolicy, LimitsError, classify
from beamfind.load.approval import (
    COVER_REASONS,
    DEFAULT_TIMER_S,
    GRANT_SLACK_S,
    NO_VOLTAGE,
    SOURCE_V,
    WARNINGS,
    Approved,
    Levels,
    clipped,
    clock_text,
    goes_back_to,
    grant_notes,
    high,
    highest_setpoint,
    input_on_notes,
    proposed_amps,
    proposed_volts,
    round_down,
    shutoff_problem,
    source_problem,
    step_of,
    tight_amps_note,
    trip_levels,
    trips_in,
)
from beamfind.load.hooks import LoadHooks
from beamfind.load.limits import (
    _KINDS,
    INPUT,
    LIMITS_WORDS,
    LOAD_LIMITS,
    LoadModelRow,
    _exact,
    above_rating,
    bound,
    by_rating,
    checked_setpoint,
    held_to,
    level_problems,
    limit_line,
    matches,
    rating_problems,
    setpoint_range,
    shutoff_last_read,
    step_problems,
    with_symbol,
)
from beamfind.load.types import (
    MIN_TIMER_S,
    MODES,
    QUANTITIES,
    ConfigureArgs,
    ConfigureResult,
    InputOffArgs,
    InputOnArgs,
    InputOnResult,
    LimitTables,
    LoadLimitsResult,
    LoadStatus,
    LowerArgs,
    Measurements,
    Mode,
    PreviewInputOnArgs,
    PreviewInputOnResult,
    RaiseArgs,
    Setpoint,
    StatusArgs,
)
from beamfind.output import readings as output_readings
from beamfind.output.approved import ApprovedChange
from beamfind.output.put_back import Change, PutBack
from beamfind.service_timer import (
    OffMark,
    TimerBook,
    TimerHooks,
    TimerPlan,
    TimerStopped,
)
from beamfind.transports.base import (
    AmbiguousIO,
    DeviceGone,
    NotSent,
    Transport,
    TransportError,
)
from beamfind.words import described
from beamfind.workers import (
    IDN_ENTRY,
    STARTUP,
    TAKEN_BACK,
    TREATED_AS_TAKEN_BACK,
    TURN_OFF_FALLBACK,
    Health,
    Refused,
    SequenceContext,
    TurnOffFirst,
    UnitState,
)

log = logging.getLogger(__name__)

# A restarted load's wait, the identity check, the stop and its reads, with room to
# spare.
TURN_OFF_S = 30.0

# All that a reply given in local shows. It names no one: a power cut does it too.
FOUND_LOCAL = "found in local: it was power-cycled, or its panel was taken back"
NOT_ANSWERING = (
    "the load isn't answering; if it's switched off, switch it on and try again"
)
PANEL_HAS_CONTROL = (
    "The panel has control. Use bench_reclaim to let Beamfind read the load"
    " again or bench_safe to turn it off."
)
NOT_SENT = "Beamfind didn't send the turn-on."
AFTER_STOP = "try again once the turn-off has finished"
CHECK_IT = "Check it at the panel."
# How often the class reads an input that should read off soon (``_wait_for_off``). A
# tripped load took 0.5 to 1.2 s to answer off (the bench, 2026-12-22), so this is soon
# enough, and it leaves few reads for a turn-off to find under way.
OFF_READ_S = 0.2
# How often it looks for a waiting turn-off between those reads, so that none waits
# longer for the wait than for a read (2026-12-22).
STOP_LOOK_S = 0.05
# Longer than a command waits after its last check, for the link's gap after a reply
# (20 ms on the one family so far). What a deadline still allows is judged as of then.
SEND_WAIT_S = 0.05
# How the notice goes on when a turn-off reached the load but wasn't confirmed.
AFTER_TURN_OFF = " after a turn-off."

# What a sequence is for, which decides how it takes and leaves remote control.
type Purpose = Literal["stop", "write", "change", "read", "query"]


def _with_way(error: ToolError) -> str:
    """A refusal as one of a preview's lines, with its next step as a sentence."""
    way = error.next_step
    return f"{error.what} {_sentence(way)}" if way else error.what


def _sentence(words: str) -> str:
    """The words as a sentence. A tool's name keeps its case."""
    first, space, rest = words.rstrip(".").partition(" ")
    first = first if "_" in first else f"{first[:1].upper()}{first[1:]}"
    return f"{first}{space}{rest}."


@dataclass(frozen=True)
class TurnOn:
    """A turn-on that passed every check, as its commit approves it."""

    mode: Mode
    setpoint: float
    step: float  # the setpoint's
    levels: Levels
    plan: TimerPlan
    changes: Mapping[str, Change]  # of the load's own settings


@equipment_class
class LoadDriver(LoadHooks, Driver):
    """An electronic load with one input, ``INPUT``. While it is on, the load draws
    power from the source, whatever happens to Beamfind or the link.

    Remote control takes the panel from whoever is at it. So Beamfind keeps remote
    only while a session holds the load, and hands the panel back after everything
    else (``begin_write``)."""

    models: ClassVar[tuple[LoadModelRow, ...]]
    instrument_label = "load"
    output_bearing = True
    turn_off_suffix = "input_off"
    quarantine_exit = "safe"
    limits_model = LOAD_LIMITS
    # One for every load, since all the drivers' paragraphs together have little room.
    instructions_paragraph = (
        "The load can keep drawing past its timer if Beamfind or the link stops. Stop it"
        " with input_off, bench_safe or the panel. If it shut itself off, the user"
        " switches it off and on at its power switch before input_on."
    )

    # The model identified last. It outlives the connection: the limits and the
    # panel's own stop depend on it while the load can't be reached.
    row: LoadModelRow | None = None
    # The identity that it came with, with the firmware.
    identity: Identity | None = None
    # The input's service timer, once the App has started (``_new_timer``).
    timer: TimerBook | None = None
    # The shutoffs that turn-ons from before 0.7 set, which nobody has put back. Their intents
    # don't say what was there before.
    _older: Sequence[Mapping[str, float]] = ()
    # The connection identified last (``identify``).
    _link: Transport | None = None
    # Whether a connection since then, whose identity wasn't accepted, showed a restart.
    _restart_seen = False
    # Replace on each reading. bench_status can read these on another thread.
    _last_levels: Mapping[str, float] = MappingProxyType({})
    # The purpose the class gave the sequence about to begin (``_sequence``).
    _named: tuple[SequenceContext, Purpose] | None = None
    # The open sequence, its purpose, whether it took remote, and what the takeover
    # check read in it.
    _framing: SequenceContext | None = None
    _purpose: Purpose = "query"
    _entered = False
    _checked: OutputState | None = None
    # What the latest reply about the input had beside it (``beside``).
    _beside: Measurements | None = None
    _direct_query = False
    # The stop under way (``_turn_off``): whether Beamfind had left the load in remote,
    # and whether the stop found a takeover that it hasn't reported yet.
    _was_held = False
    _unreported = False
    # A cover whose input is being read again, and the sequence reading it. Only a
    # reading of on in that sequence puts it back (``_record``).
    _aside: tuple[SequenceContext, Cover[Approved]] | None = None
    # Each setting that went out since the sequence began, in words.
    _sent: list[str]
    # The session that turned the input on last, until it turns it off itself.
    _on_for: str | None = None

    @classmethod
    def check_class(cls) -> None:
        if hasattr(LoadDriver, "model"):
            raise TypeError("only a family may declare a load model")
        if not cls.output_bearing or cls.quarantine_exit != "safe":
            raise TypeError(
                "a load has an input to turn off and leaves quarantine through"
                " bench_safe"
            )
        if cls.limits_model is not LOAD_LIMITS:
            raise TypeError("loads share the limits_model of volts, amps and watts")
        if cls.local_key is None:
            raise TypeError("a load's panel can take control back: set local_key")
        if not all(isinstance(row, LoadModelRow) for row in cls.models):
            raise TypeError("models must contain LoadModelRow entries")
        if (
            not getattr(cls, "trip_time", "")
            or not isinstance(getattr(cls, "trips_at_level", None), frozenset)
            or getattr(cls, "off_lag_s", 0) <= 0
            or getattr(cls, "cc_margin_steps", 0) < 1
        ):
            raise TypeError(
                "set trip_time in words, trips_at_level, off_lag_s in seconds, and"
                " cc_margin_steps to 1 or more, since a load may trip at its current"
                " level"
            )
        check_hooks(cls, LoadHooks, LoadHooks.__abstractmethods__)
        check_kept(
            cls,
            LoadDriver,
            own_methods(LoadDriver),
            "which belongs to the load class: a family doesn't change it",
        )
        if tool_effects(cls) != tool_effects(LoadDriver):
            raise TypeError("the load class declares all load tools")

    # Limits. A turn-off never reads them.

    def validate_unit(self, unit: UnitConfig) -> None:
        if unit.limits.keys() != {INPUT}:
            given = ", ".join(unit.limits) or "none"
            raise ConfigError(
                f"Load {unit.name} has one input, so it needs one limits table,"
                f" {INPUT}. You supplied {given}."
            )
        try:
            policy = self._read_policy(unit, INPUT)
        except LimitsError as e:
            raise ConfigError(f"units.{unit.name}.limits: {e}") from None
        # The model is unknown on initial load. Once identified, check new
        # values in a replacement file without blocking repair of old ones.
        if self.row is not None:
            problems = step_problems(policy, self.row, before=self.policy(INPUT))
            if problems:
                raise ConfigError(f"units.{unit.name}.limits: {' '.join(problems)}")
        problem = self.unit_problem(unit)
        if problem is not None:
            raise ConfigError(f"Load {unit.name}: {problem}")

    def check_policy(self, channel: str, policy: ChannelPolicy) -> str | None:
        if channel != INPUT:
            return f"{self.unit.name} has no input {channel}, only {INPUT}"
        if self.row is None:
            return None
        before = self.policy(INPUT)
        problems = rating_problems(policy, self.row, before=before)
        problems.extend(step_problems(policy, self.row, before=before))
        if problems:
            return "limits are out of range. " + " ".join(problems)
        return None

    def limits_misfit(self, row: LoadModelRow) -> str | None:
        return " ".join(rating_problems(self.policy(INPUT), row)).removesuffix(".")

    def _refuse_above_rating(self) -> None:
        unit = self.unit.name
        if above := above_rating(self.policy(INPUT), self._rated(), unit):
            raise ToolError(above[0], unit=unit, next_step=above[1])

    def _rated(self) -> LoadModelRow:
        """The row a "none" takes its number from."""
        if self.row is None:
            unit = self.unit.name
            raise ToolError(
                f"Beamfind hasn't identified {unit} yet, so it doesn't know the"
                " model's rating.",
                unit=unit,
                next_step=f"call {unit}_status, which identifies it",
            )
        return self.row

    def resolve(self, channel: str, policy: ChannelPolicy) -> ChannelLimit:
        """Volts and amps only, the kind a commit and a grant carry
        (``resolve_watts`` has the third)."""
        row = self._rated()
        return ChannelLimit(
            volts=bound(policy, "volts", row), amps=bound(policy, "amps", row)
        )

    def resolve_watts(self, policy: ChannelPolicy) -> float:
        return bound(policy, "watts", self._rated())

    def limit_lines(
        self,
        *,
        policies: Mapping[str, ChannelPolicy] | None = None,
        ranges: Mapping[str, LevelRange] | None = None,
    ) -> list[str]:
        if ranges is not None:  # a generator's kind of grant, never a load's
            return []
        if policies is None:
            policies = {INPUT: self.policy(INPUT)}
        return [limit_line(policy, self.row) for policy in policies.values()]

    def grant_notes(self, ranges: Mapping[str, ChannelLimit]) -> list[str]:
        policy, name = self.policy(INPUT), self.unit.name
        return grant_notes(
            self._rated(),
            policy,
            ranges[INPUT],
            name,
            self.trip_time,
            self.holds,
            self.amps_hold_in,
        )

    def _change_line(
        self, before: Mapping[str, ChannelPolicy], after: Mapping[str, ChannelPolicy]
    ) -> str:
        row = self._rated()
        old = limit_line(before[INPUT], row)
        new = limit_line(after[INPUT], row).removeprefix(f"{INPUT} ")
        return f"{self.unit.name} {old} → {new}"

    def _proposed_change(self, after: LimitTables) -> str:
        before = {INPUT: self.policy(INPUT)}
        proposed = complete_policies(self, after, LIMITS_WORDS)
        try:
            if classify(self.limits_model, before, proposed) != "raise":
                raise ToolError("The proposed limits leave nothing to raise.")
        except LimitsError as e:
            raise ToolError(str(e)) from e
        if problem := self.check_policy(INPUT, proposed[INPUT]):
            raise ToolError(f"Proposed {problem}")
        return self._change_line(before, proposed)

    # What is known of the input

    def _notice(self, ctx: SequenceContext, start: str, detail: str | None) -> None:
        """Replace this notice alone. None withdraws it."""

        def replace(notices: list[str]) -> list[str]:
            kept = [n for n in notices if not n.startswith(start)]
            if detail is not None:
                kept.append(start + detail)
            return kept

        ctx.edit_notices(replace)

    def _record_trips(
        self, ctx: SequenceContext, flags: dict[str, bool | None]
    ) -> None:
        """Every reading of the trip flags comes here. One that is set ends the cover,
        whatever the input reads: the load has shut itself off, or will read off soon."""
        if trips_in(flags):
            self._end_cover()
            self._note_left(ctx, "once it was switched off and on at its power switch")
        for flag, active in flags.items():
            if active is None:
                continue
            self._notice(
                ctx,
                self._reported(flag),
                ". Switch the load off and on at its power switch before you turn its"
                " input on again."
                if active
                else None,
            )

    def _note_trips(
        self, ctx: SequenceContext, sample: Measurements | None, when: str = ""
    ) -> list[str]:
        """Record what a turn-on or a change did to the trip flags, and return those
        set. The way back from a trip is said here, before anything that can fail."""
        if sample is None:
            return []
        self._record_trips(ctx, sample.trip_flags)
        if tripped := trips_in(sample.trip_flags):
            again = f"To use it again, {self._way_back_on(ctx)}."
            ctx.note(f"The load reported {high(tripped)}{when}. {again}")
        return tripped

    def _note_holding(
        self,
        ctx: SequenceContext,
        sample: Measurements | None,
        levels: Mapping[str, float | None],
    ) -> None:
        """Say where the load holds instead of giving what was set. Only for an input
        that reads on, with no trip. ``levels`` are the settings as last read. One that
        draws more than it's set to isn't held there, whatever it says."""
        for quantity in ("amps", "watts") if sample else ():
            level, reads = self.own_limit(quantity, levels), getattr(sample, quantity)
            says = quantity in sample.holding
            off_by = self.off_by(quantity, reads) if reads else None
            if level and off_by is not None and reads > level + off_by:
                draws = "The load draws"
                if says:
                    draws = f"The load says that it's at its limit for {quantity}, but it draws"
                ctx.note(
                    f"{draws} {with_symbol(quantity, reads)}, more than its own"
                    f" {with_symbol(quantity, level)} setting. Turn it off with"
                    f" {self.unit.name}_input_off."
                )
                continue
            if not says:
                continue
            shown = with_symbol(quantity, level) if level else _KINDS[quantity]
            ctx.note(
                f"The load is at its own {shown} setting. It holds there, and goes on"
                " drawing."
            )

    def _reported(self, flag: str) -> str:
        """How the notice about one of the load's warnings begins, with the panel's
        own name for it."""
        return f"{self.unit.name} last reported {high([flag])} ({flag.upper()})"

    def _record_level(
        self, ctx: SequenceContext, field: str, value: float | None
    ) -> None:
        if value is None or not isfinite(value):
            return
        self._last_levels = {**self._last_levels, field: value}
        # Only the warning about zero is independent of the limits in force.
        self._notice(
            ctx,
            shutoff_last_read(self.unit.name, field),
            f" {with_symbol(field, value)}. Protection may be disabled. If {INPUT} is on,"
            f" use {self.unit.name}_input_off."
            if value == 0
            else None,
        )

    # The cover: what an approved turn-on lets its session change without asking. The
    # book judges a reconnect, bench_safe, the deadline and the grant. The class ends
    # it on everything that it sees itself.

    def _cover_book(self) -> CoverBook[Approved]:
        book = self.__dict__.get("_book_of_covers")
        if book is None:
            book = self.__dict__["_book_of_covers"] = CoverBook[Approved](COVER_REASONS)
        return book

    def _end_cover(self) -> None:
        self._aside = None
        self._cover_book().end()

    def _set_cover_aside(self, ctx: SequenceContext) -> None:
        """Before a read that the cover depends on. Unless its answer puts the cover
        back, in this sequence, the cover has ended."""
        cover = self._cover_book().covers.get(INPUT)
        if cover is not None:
            self._end_cover()
            self._aside = ctx, cover

    def _put_cover_back(self, ctx: SequenceContext) -> None:
        aside, self._aside = self._aside, None
        if aside is not None and aside[0] is ctx:
            self._cover_book().covers.setdefault(INPUT, aside[1])

    def _usable_cover(
        self, ctx: SequenceContext, arming: object | None
    ) -> tuple[Cover[Approved] | None, str]:
        """The caller's cover if it may still be used, else None and why not."""
        return self._cover_book().usable(
            ctx,
            INPUT,
            arming,
            name=self.unit.name,
            clock=None if self.timer is None else self._sent_by,
        )

    def _sent_by(self) -> float:
        """When a command begun now has surely gone out, on the timer's clock."""
        return self.timer.clock() + SEND_WAIT_S

    def _forget_levels(self, ctx: SequenceContext) -> None:
        self._last_levels = {}
        for quantity in QUANTITIES:
            self._notice(ctx, shutoff_last_read(self.unit.name, quantity), None)

    def _record(
        self,
        ctx: SequenceContext,
        live: OutputState,
        *,
        asking: bool = False,
        reason: str | None = None,
    ) -> None:
        """Store the input's latest reading, or "unknown" before each new one
        (``asking``). Any reading but on ends the cover."""
        if asking:
            self._set_cover_aside(ctx)
        elif live == "on":
            self._put_cover_back(ctx)
        else:
            self._end_cover()
        details = {INPUT: {"input_reason": reason}} if reason else None
        if reason and self._purpose in ("write", "change"):
            ctx.note(reason)
        timed = output_readings.store(
            ctx.unit, [INPUT], {INPUT: live}, self.timer, time.time(), details=details
        )
        # A new connection forgets what turned the input on. Its timer doesn't.
        ctx.unit.turned_on_by = {**timed, **ctx.unit.turned_on_by}
        if live == "off":
            self._notice(ctx, self._unconfirmed(), None)
        self._found_on_notice(ctx, live)

    def _found_on_notice(self, ctx: SequenceContext, live: OutputState) -> None:
        self._notice(
            ctx,
            f"{self.unit.name} {INPUT} was found on",
            ". Beamfind has no record of turning it on since it last connected."
            if live == "on" and INPUT not in ctx.unit.turned_on_by
            else None,
        )

    def _ask(self, ctx: SequenceContext) -> tuple[OutputState, bool]:
        """Read the input afresh: its state, and whether the load answered as it
        does in local. ``observe_reply`` stores a reading that comes."""
        self._record(ctx, "unknown", asking=True)
        self._beside = None
        try:
            reply = self.read_input(ctx)
        except BaseException:
            self._end_cover()
            raise
        if reply is None:
            self._end_cover()
            return "unknown", False
        return self.input_state(reply), self.found_local(reply)

    def _last_read(self, ctx: SequenceContext) -> OutputState:
        """The input by the latest reply that had it, which can be one of the readings."""
        return ctx.unit.snapshot["channels"][INPUT]["live"]

    def before_query(self, ctx: SequenceContext, parsed: ParsedCommand) -> None:
        # From here the next reply belongs to the direct query, not the takeover check.
        self._direct_query = True
        # A direct reading replaces the input's, even if it fails, and an identity
        # check that fails leaves nothing known.
        if self.reads_input(parsed.entry.id):
            self._record(ctx, "unknown", asking=True)
        elif parsed.entry.id == IDN_ENTRY:
            self._set_cover_aside(ctx)

    def observe_reply(self, ctx: SequenceContext, entry_id: str, reply: str) -> None:
        if entry_id == IDN_ENTRY:
            # The worker has accepted the identity, even on a direct query.
            identity = ctx.unit.identity
            assert identity is not None
            self.identity = identity
            if self.row != identity.row:
                self._record(ctx, "unknown")
                self._forget_levels(ctx)
                old = tuple(self._reported(flag) for flag in WARNINGS)
                ctx.edit_notices(
                    lambda notices: [n for n in notices if not n.startswith(old)]
                )
                self.row = identity.row
        if self._framing is ctx and self._direct_query and self._heard_reply(ctx):
            # A late line can cast doubt on the takeover check as well as the
            # direct reply. Neither can establish the input state.
            self._record(ctx, "unknown")
            raise ToolError(
                "An unexpected reply made the readings uncertain.",
                next_step=f"read the load again with {self.unit.name}_status",
            )
        if entry_id == IDN_ENTRY:
            self._put_cover_back(ctx)
            return
        # Every reading of the input, the class's own and direct ones, is the latest.
        if self.reads_input(entry_id):
            why = self.why_unknown(reply)
            self._record(ctx, self.input_state(reply), reason=why)
            self._beside = self.beside(ctx, reply)
            if self._beside and (warned := trips_in(self._beside.trip_flags)):
                self._record_trips(ctx, dict.fromkeys(warned, True))
        if self._framing is ctx and self._purpose in ("query", "stop"):
            self.observe_protection(ctx, entry_id, reply)
        if self._framing is ctx and self._direct_query:
            self.check_query_reply(entry_id, reply, self._checked)

    def identify(self, ctx: SequenceContext) -> Identity:
        # Until this identity is accepted, nothing known before it stands.
        self._framing = None
        self._record(ctx, "unknown")
        new = ctx.transport is not self._link
        if new:
            self._forget_levels(ctx)
        try:
            identity = self.check_identity(self.read_identity(ctx))
        except Exception:
            if new and self.restarted(ctx.transport):
                self._restart_seen = True
            raise
        if new:
            links = [link for link in (self._link, ctx.transport) if link is not None]
            self._link = ctx.transport
            restarted = [self.restarted(link) for link in links]  # each is asked
            if any(restarted) or self._restart_seen:
                # Finding it in local is no takeover then.
                ctx.record_remote("local")
            self._restart_seen = False
        # A turn-off that wasn't confirmed still isn't, but the panel's stop in its
        # notice may have been for another model than this one's.
        start = self._unconfirmed()
        stands = any(n.startswith(start + AFTER_TURN_OFF) for n in ctx.unit.notices)
        detail = f"{AFTER_TURN_OFF} {self.panel_stop()}" if stands else None
        self._notice(ctx, start, detail)
        return identity

    def on_connect(self, ctx: SequenceContext) -> None:
        """Read the input on the worker's own connections. For a session, the
        connecting sequence itself frames the read, so status asks only once,
        a write uses its own check and a direct query never takes control."""
        if ctx.authority.session is None:
            self._read_now(ctx)

    def snapshot(self, ctx: SequenceContext) -> dict:
        if ctx.authority is not STARTUP:  # on_connect just read it at start-up
            self._read_now(ctx)
        return ctx.unit.snapshot

    def outputs_not_off(self, ctx: SequenceContext) -> list[str]:
        return output_readings.not_off({INPUT: self._read_now(ctx)})

    def idle_read(self) -> Callable[[SequenceContext], dict | None]:
        return self._idle_snapshot

    def _idle_snapshot(self, ctx: SequenceContext) -> dict | None:
        """The input for the check before a restart. The load answers only in remote,
        so each check takes the panel once, for under a second, and hands it back.
        A user at the panel then can lose an edit, which is accepted. One who took the
        panel back keeps it (``_read_now``)."""
        return None if ctx.turn_off_waiting else self.snapshot(ctx)

    def busy_reasons(self, state: UnitState, *, trust_off: bool = True) -> list[str]:
        """The input unless it is off, with the way out. Without ``trust_off``
        (``idle_read``) an off counts as unknown."""
        unit = self.unit.name
        reasons = [] if state.unreachable else super().busy_reasons(state)
        live = output_readings.not_idle(state, [INPUT], trust_off=trust_off).get(INPUT)
        found = f"last read {live}" if live else None
        if live == "off":
            found = (
                "unknown, since its panel could have turned it on after the last read"
            )
        if found is not None and (problem := self.read_problem()):
            reasons.append(
                f"{unit} {INPUT} {found}. {problem} Once the input is off at the panel,"
                " the user can run beamfind restart --force on the lab machine"
            )
        elif found is not None and state.health in (Health.QUARANTINED, Health.WEDGED):
            reasons.append(
                f"{unit} {INPUT} {found}: the load is set aside after a fault, and"
                f" {unit}_input_off or bench_safe turns it off and reads it again"
            )
        elif found is not None:
            when = ""
            if not trust_off:
                when = " (after bench_reclaim, if the user has the panel)"
            reasons.append(
                f"{unit} {INPUT} {found}: {unit}_status reads it again{when}, and"
                f" {unit}_input_off turns it off"
            )
        if self.timer is not None:
            reasons.extend(self.timer.busy_reasons())
        return reasons

    def collect_errors(self, ctx: SequenceContext) -> list[str]:
        messages, extra = self.read_messages(ctx)
        if extra:
            self._record(ctx, "unknown")
        return messages

    # A link that failed

    def recover(self, ctx: SequenceContext, error: AmbiguousIO) -> Health:
        """After a lost reply, tell a load that has stopped answering from one that
        lost a single reply. The USB port of a load that is switched off stays up, so
        only its silence shows it.

        One that doesn't answer ``*IDN?`` is absent, like an unplugged one: the next
        call opens the port again and checks the identity before anything else. If the
        lost reply wasn't that one, the link is cleared and ``*IDN?`` asked once. A
        load that answers is set aside, whatever it says, and so is one whose link
        can't be cleared: the worker does that with whatever else is raised here.

        This runs once the sequence is over, so a stop has sent all that it can. With
        another one waiting, nothing is asked and the load is set aside."""
        self._end_cover()
        if ctx.unit.identity is not None:  # a lost reply to *IDN? takes it away
            if ctx.turn_off_waiting:
                return Health.QUARANTINED
            ctx.clear()
            try:
                ctx.query(IDN_ENTRY)
            except AmbiguousIO:
                pass
            else:
                return Health.QUARANTINED
        ctx.note(NOT_ANSWERING)
        raise DeviceGone(NOT_ANSWERING) from error

    def _unconfirmed(self) -> str:
        """How the notice begins that gives the panel's own stop."""
        return f"Beamfind can't confirm that {self.unit.name} {INPUT} is off"

    def on_link_failure(self, ctx: SequenceContext) -> None:
        """The worker couldn't establish or recover the connection."""
        self._record(ctx, "unknown")
        ctx.unit.off_verified = False
        start = self._unconfirmed()
        detail = (
            ". It can't be reached to send or verify a turn-off, and stays unknown"
            f" until read. {self.panel_stop()}"
        )
        self._notice(ctx, start, detail)
        ctx.note(start + detail)

    # Remote control

    @contextmanager
    def _sequence(self, ctx: SequenceContext, purpose: Purpose) -> Iterator[None]:
        """A write sequence with its purpose named. ``turning_off`` can't name one:
        a direct query's sequence sets it too."""
        self._named = ctx, purpose
        try:
            reads = purpose not in ("write", "change")
            with self.write_sequence(ctx, turning_off=reads):
                yield
        finally:
            self._named = self._framing = None

    def begin_write(
        self, ctx: SequenceContext, *, turning_off: bool = False
    ) -> list[str]:
        """Put the load where the sequence's commands work.

        - A **stop** takes remote unless its own first look has just found the load
          still there (``_look_first``). Nothing refuses it.
        - Every other sequence first checks that a load Beamfind left in remote is
          still there (``_still_remote``). If not, nothing takes it back.
        - A **write** then needs remote and an input that reads off.
        - A **change** needs remote, and judges the input's reading (``_checked``)
          for itself.
        - A **read** needs remote too, except where the user has the panel.
        - A direct **query** never takes remote.

        Only the class names a stop or a read. Any other sequence is a query with
        ``turning_off`` and a write without it."""
        if self._framing is ctx:
            raise RuntimeError("write sequences don't nest")
        named, self._named = self._named, None
        if named is not None and named[0] is ctx:
            purpose = named[1]
        else:
            purpose = "query" if turning_off else "write"
        self._framing, self._purpose = ctx, purpose
        self._sent = []
        self._entered = False
        self._checked = None
        self._direct_query = False
        if purpose == "stop":
            if ctx.unit.remote != "held":
                self._enter(ctx)
            return []
        writes = purpose in ("write", "change")
        if writes and ctx.remote_hold() == "taken_back":
            self._refuse_taken_back(ctx)
        if writes and (why := self.read_problem()):
            raise ToolError(why, unit=self.unit.name)
        held = ctx.unit.remote == "held"
        if held and not self._still_remote(ctx):
            if purpose == "read":
                return []
            self._refuse_taken_back(ctx)
        if not held and purpose != "query":
            self._enter(ctx)
            if writes and ctx.remote_hold() == "held":
                # bench_status shows a reading only if the hold was on record before it.
                ctx.record_remote("held")
        if writes and not held:
            try:
                self._checked, _ = self._ask(ctx)
            except BaseException:
                # Nothing confirmed the new hold. A failed link skips end_write.
                ctx.record_remote("unknown")
                raise
        if purpose == "write":
            self._require_off(self._checked)
        return []

    def end_write(self, ctx: SequenceContext) -> None:
        """Keep remote while a session holds the load, after a write, and after a stop
        of a load that was in remote before it with no takeover found. Otherwise a
        stop, or any sequence that took remote, hands the panel back."""
        entered, self._entered = self._entered, False
        self._framing = None
        stop = self._purpose == "stop"
        if not (entered or stop):
            return
        self._report_found(ctx)  # it decides who gets the panel
        may_keep = self._was_held if stop else self._purpose in ("write", "change")
        if may_keep and ctx.remote_hold() == "held":
            ctx.record_remote("held")
        else:
            self._leave(ctx)

    def hand_back(self, ctx: SequenceContext) -> None:
        """The worker's hand-back, once nobody holds the load."""
        if self.read_problem():
            return  # No ordinary sequence takes control of an unsupported load.
        if ctx.unit.remote == "held" and not self._still_remote(ctx):
            return  # the panel has control already
        self._leave(ctx)

    def _enter(self, ctx: SequenceContext) -> None:
        self._entered = True
        ctx.record_remote("unknown")
        self.enter_remote(ctx)

    def _leave(self, ctx: SequenceContext) -> None:
        ctx.record_remote("unknown")
        self.leave_remote(ctx)
        ctx.record_remote("local")

    def _still_remote(self, ctx: SequenceContext) -> bool:
        """The takeover check, by reading the input (``found_local``). A load found in
        local was power-cycled or its panel was taken back, and either way it is the
        user's until they approve bench_reclaim.

        Any other answer doesn't prove that nobody touched the panel. That is why
        everything that energizes reads again what it depends on."""
        self._checked, local = self._ask(ctx)
        if local:
            self._report_local(ctx)
        return not local

    def _report_local(
        self, ctx: SequenceContext, *, remote: Literal["local", "unknown"] = "local"
    ) -> None:
        """Report a takeover, which ends the cover, and the leases and grants on the
        load. It can wait on the disk."""
        self._end_cover()
        ctx.report_takeover("a read was answered as in local", remote=remote)
        self._note_left(ctx, "after bench_reclaim, once the input reads off")
        # The worker's notice says that the user took the panel back, and how. In a
        # bench_safe it is written once the stop has answered, so it keeps those words.
        how = f", with its {self.local_key} key or its power switch."

        def reworded(notice: str) -> str:
            if not notice.startswith(TAKEN_BACK):
                return notice
            notice = notice.replace(
                f"{TAKEN_BACK} at", f"{TREATED_AS_TAKEN_BACK} at", 1
            )
            return notice.replace(how, f", {FOUND_LOCAL}.", 1)

        ctx.edit_notices(lambda notices: [reworded(n) for n in notices])

    def _refuse_taken_back(
        self, ctx: SequenceContext, *, for_limits: bool = False
    ) -> NoReturn:
        unit = self.unit.name
        way = (
            "use bench_reclaim, which the user approves, before reading or changing"
            " settings"
        )
        if not for_limits:
            way += f". {unit}_input_off still works"
        raise ToolError(
            f"{TREATED_AS_TAKEN_BACK} ({ctx.takeover_why or FOUND_LOCAL}), so nothing"
            " was changed",
            unit=unit,
            next_step=way,
        )

    def _require_off(self, live: OutputState | None) -> None:
        """Refuse a write unless its own sequence read the input off."""
        unit = self.unit.name
        if live == "on":
            raise ToolError(
                f"{unit} {INPUT} is on, so nothing was changed.",
                unit=unit,
                next_step=f"turn it off with {unit}_input_off first",
            )
        if live != "off":
            raise ToolError(
                f"{unit} {INPUT} is unknown: it didn't read on or off, so nothing was"
                " changed.",
                unit=unit,
                next_step=(
                    f"{unit}_status reads it again, and {unit}_input_off turns it off"
                ),
            )

    def _read_now(self, ctx: SequenceContext) -> OutputState:
        """The input now, taking remote for the read where that is allowed. While
        the user has the panel it is unknown."""
        self._record(ctx, "unknown", asking=True)
        if self.read_problem() or ctx.remote_hold() == "taken_back":
            return "unknown"
        with self._sequence(ctx, "read"):
            live = self._read_in_frame(ctx)
        if self._heard_reply(ctx):
            self._record(ctx, "unknown")
            return "unknown"
        return live

    def _read_in_frame(self, ctx: SequenceContext) -> OutputState:
        """Use the takeover check if it already read the input in this sequence."""
        return self._checked if self._checked is not None else self._ask(ctx)[0]

    # The service timer

    def service_timer(self) -> TimerHooks:
        """The input's timer. A clean stop of the service ends it early, since a load
        left on goes on drawing with nothing to turn it off."""
        return TimerHooks(
            new_book=self._new_timer,
            turn_off=self._timer_off,
            clean_stop=self._clean_stop,
        )

    def _new_timer(
        self,
        unit: str,
        state_dir: Path,
        *,
        state: UnitState,
        clock: Callable[[], float],
        wall: Callable[[], float],
        edit_notices: Callable[[Callable[[list[str]], list[str]]], None],
        on_change: Callable[[], None],
    ) -> TimerBook:
        """The load's timer book, kept as ``timer``."""
        self.timer = TimerBook(
            unit,
            self.unit.known_as,
            self.unit.limits,
            state_dir,
            instrument=self.instrument_label,
            off_tool=f"{unit}_input_off",
            clock=clock,
            wall=wall,
            edit_notices=edit_notices,
            on_change=on_change,
            on_update=lambda: output_readings.refresh_timers(state, self.timer),
        )
        return self.timer

    def _timer_off(
        self,
        ctx: SequenceContext,
        channel: str,
        *,
        emergency: bool,
        sending: Callable[[], AbstractContextManager[None]],
    ) -> OutputState:
        """The timer's own turn-off (``ChannelTurnOff``). The timer's item marks each
        one with ``sending`` and ends the timer itself."""
        report = self._turn_off(ctx, emergency=emergency, sending=sending)
        return report.outputs[channel]

    def _clean_stop(self, ctx: SequenceContext) -> bool:
        """Turn the input off if a timer is pending (``TimerHooks.clean_stop``). An
        input on without one was left on by choice, or turned on at the panel."""
        if self.timer is None or self.timer.pending_op(INPUT) is None:
            return False
        self._turn_off(ctx, emergency=ctx.identity_delegated)
        return True

    # Putting the load's own shutoffs back

    @property
    def changed(self) -> PutBack:
        """What the last turn-on changed of them (``output.put_back``)."""
        return self.__dict__.setdefault("_changed", PutBack())

    def read_journal(self, journal: Journal) -> None:
        try:
            turn_ons = [
                op["detail"]
                for op in journal.operations(unit=self.unit.name)
                if "levels" in op["detail"]
                and op["detail"].get("serial") == self.unit.known_as
            ]
            if turn_ons and "changes" in turn_ons[-1]:
                self.changed.begin(turn_ons[-1]["changes"])
            else:
                self._older = [detail["levels"] for detail in turn_ons]
        except Exception:  # the turn-ons go on without it
            log.exception("%s: couldn't read what to put back", self.unit.name)

    def _same(self, name: str, was_set: float, held: float) -> bool:
        quantity = self.limited_by(name)
        if quantity is None:
            return was_set == held
        return held_to(was_set, held, step_of(self._rated(), quantity))

    def _own_before(self, held: Mapping[str, float | None]) -> dict[str, float | None]:
        """What the load held before our own turn-ons, by what it holds now. Where that's just
        what an older one set, it's the bench limit, once."""
        if self._older and None not in held.values():
            older, self._older = self._older, ()
            policy, row = self.policy(INPUT), self._rated()
            for levels in older:
                if all(self._same(q, levels[q], held[q]) for q in QUANTITIES):
                    ours = self.changed_to(Levels(**levels)).items()
                    limits = {name: self.limited_by(name) for name, _ in ours}
                    self.changed.begin(
                        {
                            n: (bound(policy, q, row), v)
                            for n, v in ours
                            if (q := limits[n])
                        }
                    )
        return {**held, **self._ours(held)}

    def _ours(self, held: Mapping[str, float | None]) -> dict[str, float | None]:
        """What was there before, for each setting that nobody has changed since."""
        ours = self.changed.still_ours(held, self._same)
        return {name: v for name, v in ours.items() if self.part_of(name) in ours}

    def _back(self, before: Mapping[str, float | None]) -> dict[str, float]:
        """What goes back: what was there, and never above a bench limit with a number. Not
        what was unread, nor a level of 0, which is never sent."""
        policy, row, back = self.policy(INPUT), self._rated(), {}
        for name, value in before.items():
            quantity, most = self.limited_by(name), self.most_sent.get(name, value)
            if value is None or (quantity and not value):
                continue
            if quantity and not by_rating(policy, quantity, row):
                step = step_of(row, quantity)
                most = round_down(bound(policy, quantity, row), step)
            back[name] = min(value, most)
        return back

    def _own_levels(self, changes: Mapping[str, Change]) -> dict[str, float | None]:
        """The three levels as they go back, for people."""
        return self.shown(self._back({n: c.before for n, c in changes.items()}))

    def changes_due(self, state: UnitState) -> bool:
        """Never while a shutoff is on record: a write has crashed a load that had tripped (the
        bench)."""
        live = state.snapshot.get("channels", {}).get(INPUT, {}).get("live")
        tripped = tuple(self._reported(flag) for flag in WARNINGS)
        return (
            bool(self.changed.due or self._older)
            and live == "off"
            and not any(notice.startswith(tripped) for notice in state.notices)
        )

    # untested: owon-put-back
    # untested: bk-put-back
    def put_changes_back(self, ctx: SequenceContext) -> None:
        try:
            # A write's sequence begins with the input read off.
            with self._sequence(ctx, "write"), ctx.optional_io([]):
                self._put_back(ctx)
        except (ToolError, Refused, TurnOffFirst) as why:
            log.info("%s: its shutoffs don't go back yet: %s", self.unit.name, why)

    def _put_back(self, ctx: SequenceContext) -> None:
        sample = self.read_measurements(ctx)
        if sample is None or shutoff_problem(sample.trip_flags):
            return
        held = self.read_changed(ctx)
        if self._heard_reply(ctx):
            self._record(ctx, "unknown")
        # One reading that's missing or in doubt is enough to leave it all.
        if None in held.values() or self._last_read(ctx) != "off":
            return
        self._own_before(held)
        back = self._back(self._ours(held))
        with self._energizing(ctx, "levels", putting_back=True):
            for name, value in back.items():
                self.put_setting(ctx, name, value)
        self.check_set(ctx, "shutoff setting")
        now = self.read_changed(ctx) if back else held
        self.changed.due = {
            name: change
            for name, change in self.changed.due.items()
            if name in back
            and (now[name] is None or not self._same(name, back[name], now[name]))
        }
        if not self.changed.due:
            self._note_left(ctx, None)

    def _note_left(self, ctx: SequenceContext, when: str | None) -> None:
        """That the load's own shutoffs can't go back yet. None withdraws it."""
        detail = None
        if when and (levels := self._own_levels(self.changed.due)):
            detail = (
                f" {goes_back_to(levels)} {when}, or when you set them at the panel."
            )
        self._notice(ctx, f"{self.unit.name}'s own shutoffs", detail)

    # Turning off

    def _turn_off(
        self,
        ctx: SequenceContext,
        *,
        emergency: bool,
        sending: Callable[[], AbstractContextManager[None]] | None = None,
    ) -> SafeReport:
        """Every Beamfind turn-off (``_switch_off``). Unless it ends with a reading of
        off that can be trusted, a notice then gives the panel's own stop."""
        self._end_cover()  # whatever comes of this, the approval is over
        if ctx.authority.session == self._on_for:
            self._on_for = None
        live: OutputState = "unknown"
        try:
            report = self._switch_off(ctx, emergency=emergency, sending=sending)
            live = report.outputs[INPUT]
            return report
        finally:
            if live != "off":
                self._notice(
                    ctx, self._unconfirmed(), f"{AFTER_TURN_OFF} {self.panel_stop()}"
                )

    def _switch_off(
        self,
        ctx: SequenceContext,
        *,
        emergency: bool,
        sending: Callable[[], AbstractContextManager[None]] | None,
    ) -> SafeReport:
        """Turn the input off and read it back. Once this runs, no lease, drain,
        quarantine, limit or reading stops it.

        1. A poisoned link, or any with ``emergency``, is cleared and its identity
           checked before any write.
        2. A load Beamfind left in remote is asked whether it is still there
           (``_look_first``), since a stop that took remote unasked would hide that
           its panel was taken back. Whatever the answer, the turn-off goes out.
        3. The input is off only if this connection's own read after the turn-off
           says so. If that read is answered as in local, the panel was unlocked in
           between and the turn-off may not have counted: it goes out once more.
        4. If a line that could be a reply turns up at any point after the turn-off,
           the input's reading may have answered something else, so it is unknown.
        5. A timer pending as the last turn-off went out ends once the input is off by
           those rules, and on nothing less. Saving that comes last. The timer's item
           does both itself (``sending``).

        A takeover is only remembered until the turn-off has been read back. Reporting
        it saves the leases and writes the journal, and the turn-off waits for
        neither. It is reported once, even by a stop that fails partway."""
        unit = self.unit.name
        transport = ctx.transport
        if transport is None:
            raise ToolError("Beamfind is not connected to the load.", unit=unit)
        if emergency or transport.poisoned:
            self._clear_link(ctx)
            self.identify(ctx)
        self._was_held = ctx.unit.remote == "held"
        self._unreported = False
        mark: OffMark | None = None

        def send_off() -> None:
            nonlocal mark
            if sending is not None:
                with sending():
                    self.send_off(ctx)
                return
            if self.timer is not None:
                mark = self.timer.before_off(INPUT)
            self.send_off(ctx)

        try:
            if self._was_held:
                self._look_first(ctx)
            for last in (False, True) if self.answers_late else (True,):
                self._record(ctx, "unknown")
                with self._sequence(ctx, "stop"):
                    send_off()
                    self._heard_reply(ctx)  # what came before the turn-off
                    live, local = self._ask(ctx)
                    if local:
                        self._unreported = True
                        self._enter(ctx)
                        send_off()
                        live, _ = self._ask(ctx)
                    readings = self.read_measurements(ctx)
                    live = self._last_read(ctx)
                doubtful = self._heard_reply(ctx)
                if last or not doubtful:
                    break
        finally:
            self._report_found(ctx)  # if the link failed before end_write could
        if doubtful:
            live = "unknown"
            self._record(ctx, live)
        if live == "off":
            ctx.unit.off_verified = True
            detail = "off, read after the turn-off"
            if self.timer is not None and mark is not None:
                self.timer.verified_off(INPUT, mark)
                if problem := self.timer.write_end_record():
                    ctx.note(problem)
        elif live == "on":
            detail = "on, read after the turn-off"
        else:
            why = ctx.unit.snapshot["channels"][INPUT].get("input_reason")
            why = why or "no reading after the turn-off that can be trusted"
            detail = f"unknown: {why.rstrip('.')}"
        detail += f". It measures {readings}." if readings else ". No measurements."
        if live != "off":
            ctx.note(
                f"{unit} {INPUT} reads {live} after this turn-off. {self.panel_stop()}"
            )
        return SafeReport(unit=unit, outputs={INPUT: live}, details={INPUT: detail})

    def _heard_reply(self, ctx: SequenceContext) -> bool:
        """Note what the load sent unasked since the last look. Return whether any of
        it could be a reply."""
        messages, could_be_reply = self.read_messages(ctx)
        for message in messages:
            ctx.note(message)
        return could_be_reply

    def _look_first(self, ctx: SequenceContext) -> None:
        """Remember a takeover if a load Beamfind left in remote answers as in local.

        No failure here ends the stop but a lost connection, which it can't go on
        without: it starts again on a new one. Unless the load says that its input is
        on or off, the stop takes remote, which it may no longer have."""
        live, local = "unknown", False
        try:
            live, local = self._ask(ctx)
        except DeviceGone:
            raise
        except Exception as e:  # noqa: BLE001 - noted, and the turn-off goes on
            ctx.note(
                f"The check for a takeover failed ({described(e)}). The turn-off went"
                " on without it."
            )
        self._unreported = local
        if live == "unknown":
            ctx.record_remote("local" if local else "unknown")
        if ctx.transport is not None and ctx.transport.poisoned:
            self._clear_link(ctx)
            self.identify(ctx)

    def _report_found(self, ctx: SequenceContext) -> None:
        """Report the takeover a stop found, unless it has done so already."""
        if not self._unreported:
            return
        self._unreported = False
        self._report_local(ctx, remote="unknown")
        ctx.note(
            f"{self.unit.name} was {FOUND_LOCAL}. Writes are refused until the user"
            " approves bench_reclaim."
        )

    def _clear_link(self, ctx: SequenceContext) -> None:
        try:
            ctx.clear()
        except DeviceGone:
            raise
        except Exception as e:
            self._record(ctx, "unknown")
            unit = self.unit.name
            raise ToolError(
                f"{unit}'s link couldn't be cleared: {described(e)}",
                unit=unit,
                next_step=self.panel_stop(),
            ) from e

    def make_safe(self, ctx: SequenceContext) -> SafeReport:
        return self._turn_off(ctx, emergency=False)

    def emergency_off(self, ctx: SequenceContext) -> SafeReport:
        return self._turn_off(ctx, emergency=True)

    @tool(name="input_off", title="Turn off the load's input", effect=Effect.CONFIGURE)
    async def input_off(self, call: CallContext, args: InputOffArgs) -> SafeReport:
        """Ask the load to turn its input off and check whether it reads off.
        This session may use it without asking, and it jumps the queue. It works past
        leases, a restart and faults, and while the user has the panel, then hands the
        panel back. That can interrupt someone at the panel. Another session or a grant
        can turn the input on again. The result says so. Check the reading for off, on
        or unknown."""

        def stop(ctx: SequenceContext, _: object) -> SafeReport:
            report = self._turn_off(ctx, emergency=ctx.identity_delegated)
            if report.outputs[INPUT] != "off":
                ctx.note(f"{TURN_OFF_FALLBACK}.")  # the panel's way is noted already
            return report

        return await self.own_stop(call, None, [INPUT], stop, deadline_s=TURN_OFF_S)

    # The other tools

    def _status(
        self,
        ctx: SequenceContext,
        after: LimitTables | None = None,
        arming: object | None = None,
    ) -> LoadStatus:
        identity = ctx.unit.identity
        assert identity is not None
        empty = LoadStatus(
            model=identity.row.idn_model,
            serial=identity.serial,
            firmware=identity.firmware,
            row=identity.row,
            limits=self.limit_lines()[0],
            change=self._proposed_change(after) if after is not None else None,
        )
        result = empty.model_copy()
        self._record(ctx, "unknown", asking=True)
        result.input_reason = self.read_problem()
        if ctx.remote_hold() == "taken_back":
            result.input_reason = PANEL_HAS_CONTROL
        if result.input_reason is None:
            sample = None
            with self._sequence(ctx, "read"):
                if ctx.remote_hold() == "taken_back":
                    result.input_reason = PANEL_HAS_CONTROL
                else:
                    try:
                        with ctx.optional_io([]):
                            sample = self._read_details(ctx, result)
                    except TurnOffFirst:
                        self._record(ctx, "unknown")
                        raise ToolError(
                            "A turn-off is waiting. Status was interrupted.",
                            next_step=AFTER_STOP,
                        ) from None
            if self._heard_reply(ctx):
                # A second reply could have displaced a reading anywhere in the sequence.
                self._record(ctx, "unknown")
                result, sample = empty, None
                result.input_reason = "An unexpected reply made the readings uncertain."
            self._record_trips(ctx, result.trip_flags)
            for field, value in result.levels.items():
                self._record_level(ctx, field, value)
            if result.input == "on" and not trips_in(result.trip_flags):
                self._note_holding(ctx, sample, result.levels)
        if self.timer is not None:
            result.timer = self.timer.view(INPUT)
        cover, _ = self._usable_cover(ctx, arming)
        if cover is not None:
            result.cover = asdict(cover.envelope)
        result.notices = [*ctx.unit.notices, *self.limit_notices()]
        if ctx.frozen_notice:
            result.notices.append(ctx.frozen_notice)
        return result

    def _read_details(
        self, ctx: SequenceContext, result: LoadStatus
    ) -> Measurements | None:
        result.input = self._read_in_frame(ctx)
        if result.input == "unknown":
            result.input_reason = "The input didn't read on or off."
        result.mode = self.read_mode(ctx)
        if reason := ctx.unit.snapshot["channels"][INPUT].get("input_reason"):
            result.input = "unknown"
            result.input_reason = reason
        result.setpoints = {mode: self.read_setpoint(ctx, mode) for mode in MODES}
        result.levels = self.read_levels(ctx)
        result.remote_sense = self.read_remote_sense(ctx)
        result.short = self.read_short(ctx)
        result.test_program = self.read_test_program(ctx)
        if sample := self.read_measurements(ctx):
            result.readings = {
                "volts": sample.volts,
                "amps": sample.amps,
                "watts": sample.watts,
            }
            result.trip_flags = sample.trip_flags
        if result.input == "on" and trips_in(result.trip_flags):
            # It can have shut off since its first reading.
            result.input, local = self._ask(ctx)
            if local:
                self._report_local(ctx)
                result.input_reason = PANEL_HAS_CONTROL
            elif result.input == "unknown":
                result.input_reason = "The input didn't read on or off."
        elif result.input != (latest := self._last_read(ctx)):
            result.input = latest
            why = ctx.unit.snapshot["channels"][INPUT].get("input_reason")
            result.input_reason = why
        return sample

    @tool(name="status", title="Load status", effect=Effect.PASSIVE)
    async def status(self, call: CallContext, args: StatusArgs) -> LoadStatus:
        """Check whether the load is drawing and read its settings and timer.
        Null readings are unknown. setpoints are the stored settings, in amps (cc),
        volts (cv), ohms (cr) and watts (cp). levels are the load's own shutoff
        settings, and trip_flags its shutoff warnings. timer is the pending turn-off:
        its deadline, the seconds left and whether it is overdue. cover is this
        session's approval to change the setting without asking: its mode and the
        shutoff settings it was approved with. To preview a limits raise, give after
        with volts, amps and watts for INPUT, and copy the returned change line
        exactly into the raise. Reading takes remote control, which can interrupt
        someone at the panel."""
        unit = self.unit.name
        return await call.app.workers[unit].submit(
            lambda ctx: self._status(ctx, args.after, call.app.arming),
            label=f"{unit}_status",
            authority=call.authority,
            writes=False,
            deadline_s=self.call_s,
        )

    # Settings. Each is read back in the sequence that sends it.

    def _check(self) -> str:
        return f"check what the load holds with {self.unit.name}_status"

    def _at_the_panel(self, ctx: SequenceContext, free: str, held: str) -> str:
        """What the user does at the panel: ``free`` as it is if nobody holds the load.
        While a session holds it the panel is locked, and unlocking it there would
        count as taking it back. So ``held`` comes after a release by that session,
        which can be another one than the caller's. Unless the input reads off, a
        turn-off comes before that, since a release leaves the input as it is."""
        if ctx.remote_hold() != "held":
            return free
        first = "release it with bench_release"
        if self._checked != "off":
            first = f"turn the input off with {self.unit.name}_input_off and {first}"
        return (
            f"Have the session that holds the load {first}, then {held} at the panel."
        )

    def _short_advice(self, ctx: SequenceContext) -> str:
        """Report SHORT alongside a different read-back without assuming the cause."""
        if ctx.turn_off_waiting or self.read_short(ctx) != "on":
            return ""
        way = self._at_the_panel(
            ctx, "Turn it off at the panel first.", "turn SHORT off"
        )
        return f" The change was not applied. SHORT is on. {way}"

    def _write_mode(self, ctx: SequenceContext, mode: Mode) -> None:
        ctx.check_cancelled()
        self.set_mode(ctx, mode)
        self._sent.append(f"mode {mode}")
        actual = self.read_mode(ctx)
        self.check_set(ctx, "mode")
        if actual != mode:
            why = f"Requested {mode}. The load's mode now reads {actual or 'unknown'}."
            if actual is not None:
                why += self._short_advice(ctx)
            raise ToolError(why, next_step=self._check())

    def _write_setpoint(
        self, ctx: SequenceContext, mode: Mode, value: float, step: float
    ) -> float:
        """Send a checked setpoint for the active mode, and return its read-back."""
        ctx.check_cancelled()
        self.set_setpoint(ctx, mode, value)
        self._sent.append(f"setting {with_symbol(mode, value)}")
        readback = self.read_setpoint(ctx, mode)
        self.check_set(ctx, "setting")
        if readback is None or not matches(value, readback, step):
            shown = readback if readback is not None else "unknown"
            why = (
                f"Requested {mode} setting {_exact(value)}. The load's {mode}"
                f" setting now reads {shown}."
            )
            if readback is not None:
                why += self._short_advice(ctx)
            raise ToolError(why, next_step=self._check())
        return readback

    # untested: bk-limits-first
    def _check_own_limit(self, ctx: SequenceContext, mode: Mode, value: float) -> None:
        """Refuse a setting outside a turn-on that the load's own shutoff setting would
        cap (``limits_first``), since only a turn-on sets that one."""
        quantity = {"cc": "amps", "cv": "volts", "cp": "watts"}.get(mode)
        if not self.limits_first or quantity is None:
            return
        level = self.own_limit(quantity, self.read_levels(ctx))
        if level is None or value <= level:
            return
        raise ToolError(
            f"No setting was sent. The load takes none above its own {_KINDS[quantity]}"
            f" shutoff setting, which is {with_symbol(quantity, level)} now, and only a"
            " turn-on sets that.",
            next_step=f"give {with_symbol(mode, value)} to"
            f" {self.unit.name}_preview_input_on. The turn-on that it proposes sets both",
        )

    def _send_levels(self, ctx: SequenceContext, levels: Levels) -> None:
        """Send the three trip levels, with the input off."""
        with self._energizing(ctx, "levels"):
            for quantity in QUANTITIES:
                level = getattr(levels, quantity)
                self.set_level(ctx, quantity, level)
                self._sent.append(f"shutoff {with_symbol(quantity, level)}")
            self.set_shutoff(ctx, levels)

    def _write_levels(self, ctx: SequenceContext, levels: Levels) -> Levels:
        """Send the trip levels and read them back."""
        self._send_levels(ctx, levels)
        return self._read_back_levels(ctx, levels)

    def _read_back_levels(self, ctx: SequenceContext, levels: Levels) -> Levels:
        """The trip levels just sent, as read back. One that reads 0 or nothing never
        matches."""
        found = self.read_levels(ctx)
        self.check_set(ctx, "shutoff setting")
        for quantity, level in found.items():
            self._record_level(ctx, quantity, level)
        if wrong := self._level_problem(found, levels):
            raise ToolError(f"{wrong}.", next_step=self._check())
        return Levels(**found)

    def _level_problem(
        self, found: Mapping[str, float | None], approved: Levels
    ) -> str | None:
        """The first shutoff setting that doesn't read as approved, or None."""
        if problem := self.shutoff_problem(approved):
            return problem
        row = self._rated()
        for quantity in QUANTITIES:
            wanted, level = getattr(approved, quantity), found[quantity]
            if not level or not held_to(wanted, level, step_of(row, quantity)):
                reads = "unknown" if level is None else with_symbol(quantity, level)
                return (
                    f"The {_KINDS[quantity]} shutoff setting reads {reads}, not the"
                    f" approved {with_symbol(quantity, wanted)}"
                )
        return None

    def _panel_problem(self, ctx: SequenceContext) -> str | None:
        """What is set at the panel that no input may be on with, or that can't be
        read, with the way out. None if all three read as they must."""
        program = self.read_test_program(ctx)
        if program != "normal":
            if program is None:
                way = self._at_the_panel(ctx, CHECK_IT, "check the test program")
                return f"The test program couldn't be read. {way}"
            way = self._at_the_panel(
                ctx, "Select the normal mode at the panel.", "select the normal mode"
            )
            return (
                f"The {program} test program is selected, and turning the input on"
                f" would start it. {way}"
            )
        for what, name, state in (
            ("SHORT", "SHORT", self.read_short(ctx)),
            ("Remote sense", "remote sense", self.read_remote_sense(ctx)),
        ):
            if state == "on":
                way = self._at_the_panel(
                    ctx, "Turn it off at the panel.", f"turn {name} off"
                )
                return f"{what} is on. {way}"
            if state != "off":
                way = self._at_the_panel(ctx, CHECK_IT, f"check {name}")
                return f"{what} couldn't be read. {way}"
        return None

    def _allowed(self, mode: Mode, levels: Levels) -> tuple[float, float]:
        """The setpoints that these trip levels allow: what a change is checked
        against, and what the notes show."""
        row = self._rated()
        highest = highest_setpoint(row, levels, mode, self.cc_margin_steps)
        return setpoint_range(row, self.policy(INPUT), mode, highest)

    def _levels(self, volts: float, amps: float) -> Levels:
        return trip_levels(self._rated(), self.policy(INPUT), volts, amps)

    def _checked_setpoint(self, mode: Mode, value: Setpoint) -> tuple[float, float]:
        """A setpoint that the bench limits and the model allow, and its step."""
        raise_tool = f"{self.unit.name}_limits_raise"
        return checked_setpoint(
            self._rated(), self.policy(INPUT), mode, value, raise_tool=raise_tool
        )

    def _approved_setpoint(
        self,
        mode: Mode,
        value: Setpoint,
        levels: Levels,
        *,
        grant: ChannelLimit | None = None,
        approved: bool = False,
    ) -> tuple[float, float]:
        """A setpoint that these trip levels allow, and its step. A refusal names only
        what bounds it: the bench limits, the grant that clips a proposal, the
        envelope the user approved, or the call's own. In cp the cap itself is allowed:
        a load that trips there turns itself off, which is safe, or holds there."""
        number, step = self._checked_setpoint(mode, value)
        if number <= self._allowed(mode, levels)[1]:
            return number, step
        unit, limits = self.unit.name, self.ceilings(INPUT)
        bounds = [
            (
                self._levels(limits.volts, limits.amps),
                "The bench limits allow",
                f"raise the bench limits with {unit}_limits_raise",
            )
        ]
        if grant is not None:
            volts = min(limits.volts, grant.volts)
            amps = min(limits.amps, grant.amps)
            bounds.append((self._levels(volts, amps), "The grant allows", None))
        if approved:
            kind = {"cc": "current", "cv": "voltage", "cp": "power"}.get(mode)
            who, more = f"The approved {kind} setting goes", self._way_back_on()
        else:
            who = "These shutoff settings allow"
            higher = {"cc": "max_amps", "cv": "max_volts"}
            more = f"give a higher {higher.get(mode, 'max_volts or max_amps')}"
        bounds.append((levels, who, more))
        for bounding, who, more in bounds:
            most = self._allowed(mode, bounding)[1]
            if number > most:
                break
        shown = with_symbol(mode, most)
        near = with_symbol("amps", bounding.amps)
        does = "only holds" if "amps" in self.holds else "may shut off"
        why = f" At {near} the load {does}." if mode == "cc" else ""
        raise ToolError(
            f"No setting was sent. {who} up to {shown}.{why}",
            next_step=f"choose {shown} or less. For more, {more}"
            if more
            else "choose a setting within the grant and preview again. For more, request a"
            " new grant with bench_arm",
        )

    def _way_back_on(self, ctx: SequenceContext | None = None) -> str:
        """The way to a new approval. With ``ctx``, and a trip on record, that takes the
        load's power switch first: nothing sent to it is sure to clear a trip."""
        unit = self.unit.name
        trips = tuple(self._reported(flag) for flag in WARNINGS)
        if ctx is not None and any(n.startswith(trips) for n in ctx.unit.notices):
            return (
                f"turn {INPUT} off with {unit}_input_off, switch the load off and on at"
                f" its power switch, then start again with {unit}_preview_input_on"
            )
        return (
            f"turn it off with {unit}_input_off, then get a new approval with"
            f" {unit}_preview_input_on and {unit}_input_on"
        )

    def _require_cover(self, ctx: SequenceContext, arming: object | None) -> Approved:
        cover, why = self._usable_cover(ctx, arming)
        if cover is None:
            raise ToolError(
                f"{self.unit.name} {INPUT} is on and {why}, so nothing was changed.",
                unit=self.unit.name,
                next_step=self._way_back_on(ctx),
            )
        return cover.envelope

    def _surprise(self, ctx: SequenceContext, approved: Approved) -> str | None:
        """What the load holds that its approval doesn't, or that can't be read: with
        nobody holding it, someone at the panel can change anything."""
        mode = self.read_mode(ctx)
        if mode != approved.mode:
            return (
                f"The mode reads {mode or 'unknown'}, not the approved {approved.mode}."
            )
        if problem := self._panel_problem(ctx):
            return problem
        levels = self.read_levels(ctx)
        for quantity, level in levels.items():
            self._record_level(ctx, quantity, level)
        if wrong := self._level_problem(levels, approved.levels):
            return f"{wrong}."
        # The bench limits can have been lowered since the approval.
        if problems := level_problems(levels, self.policy(INPUT), self._rated()):
            return " ".join(problems)
        if sample := self.read_measurements(ctx):
            self._record_trips(ctx, sample.trip_flags)
            if tripped := trips_in(sample.trip_flags):
                return f"The load reported {high(tripped)}."
        return None

    def _change_live(
        self, ctx: SequenceContext, args: ConfigureArgs, arming: object | None
    ) -> ConfigureResult:
        """Change the setpoint while the input is on, under the caller's cover.

        A request that the cover doesn't allow is refused, and the cover stands.
        Anything the load holds that wasn't approved ends it. The input is read last,
        so that nothing else read here can be newer, and again after the change."""
        unit = self.unit.name
        approved = self._require_cover(ctx, arming)
        if args.mode not in (None, approved.mode):
            raise ToolError(
                f"{unit} {INPUT} is on in {approved.mode}, so its mode can't change: it"
                " would go live at the new mode's stored setting.",
                unit=unit,
                next_step=self._way_back_on(),
            )
        if args.setpoint is None:
            raise ToolError(
                f"{unit} is in {approved.mode} already. Give setpoint to change its setting."
            )
        value, step = self._approved_setpoint(
            approved.mode, args.setpoint, approved.levels, approved=True
        )
        try:
            with ctx.optional_io([]):
                surprise = self._surprise(ctx, approved)
                live, local = self._ask(ctx)
                warned = trips_in(self._beside.trip_flags) if self._beside else []
                if warned and surprise is None:
                    surprise = f"The load reported {high(warned)}."
        except TurnOffFirst:
            raise ToolError(
                "A turn-off is waiting. No setting was sent.", next_step=AFTER_STOP
            ) from None
        if local:
            self._report_local(ctx)
            self._refuse_taken_back(ctx)
        if self._heard_reply(ctx):
            surprise = "An unexpected reply made the readings uncertain."
        if surprise is None and live != "on":
            surprise = f"{INPUT} now reads {live}."
        if surprise is not None:
            self._end_cover()
            raise ToolError(
                f"{surprise} No setting was sent, and the approval has ended.",
                unit=unit,
                next_step=self._way_back_on(ctx),
            )
        self._require_cover(ctx, arming)  # it can have ended during those reads
        if ctx.turn_off_waiting:
            raise ToolError(
                "A turn-off is waiting. No setting was sent.", next_step=AFTER_STOP
            )
        ctx.check_cancelled()
        try:
            readback = self._write_setpoint(ctx, approved.mode, value, step)
            live = self._confirm_change(ctx)
        except BaseException as error:
            self._end_cover()
            error.add_note(f"The approval has ended: {self._way_back_on(ctx)}.")
            raise
        return ConfigureResult(mode=approved.mode, setpoint=readback, input=live)

    def _confirm_change(self, ctx: SequenceContext) -> OutputState:
        """Read what a live change did. The cover stands only if the input reads on and
        no shutoff warning is set. A waiting turn-off comes before each of these reads."""
        live: OutputState = "unknown"
        local, waiting, tripped = False, False, []
        try:
            with ctx.optional_io([]):
                sample = self.read_measurements(ctx)
                tripped = self._note_trips(ctx, sample)
                live, local = self._ask(ctx)
                tripped = tripped or self._note_trips(ctx, self._beside)
                if tripped:
                    live, local = self._wait_for_off(ctx, live, local)
        except TurnOffFirst:
            waiting = True
            self._record(ctx, live)
        if local:
            self._report_local(ctx)
        if self._heard_reply(ctx):
            live = "unknown"
            self._record(ctx, live)
        # A reading that failed can have ended the cover, though the input reads on.
        if live == "on" and not tripped and INPUT in self._cover_book().covers:
            self._note_holding(ctx, sample, self._last_levels)
            return live
        self._end_cover()
        if waiting:
            ctx.note(
                "A turn-off is waiting, so the input wasn't read after the change."
            )
        else:
            self._note_reading(ctx, live, "change", tripped=bool(tripped))
        way = ""
        if live == "off" and not tripped:
            way = f" To turn it on again, start with {self.unit.name}_preview_input_on."
        ctx.note(f"The approval has ended.{way}")
        return live

    def _configure(
        self, ctx: SequenceContext, args: ConfigureArgs, arming: object | None
    ) -> ConfigureResult:
        check = self._check()
        with ctx.report_writes_on_error(), self._sequence(ctx, "change"):
            if self._checked == "on":
                return self._change_live(ctx, args, arming)
            self._require_off(self._checked)
            # untested: bk-after-a-trip
            # One that shut itself off may come on again by itself, with this setting.
            if self._beside and (why := shutoff_problem(self._beside.trip_flags)):
                raise ToolError(f"{why} No setting was sent.", unit=self.unit.name)
            mode = args.mode or self.read_mode(ctx)
            if mode is None:
                raise ToolError(
                    "The active mode is unknown. No setting was sent.",
                    next_step=f"{check}, then give mode as well as setpoint",
                )
            setting = None
            if args.setpoint is not None:
                setting = self._checked_setpoint(mode, args.setpoint)
                self._check_own_limit(ctx, mode, setting[0])
            if self._heard_reply(ctx):
                self._record(ctx, "unknown")
                raise ToolError(
                    "An unexpected reply made the input reading uncertain."
                    " No settings were sent.",
                    next_step=check,
                )

            if args.mode is not None:
                self._write_mode(ctx, mode)
            readback = None
            if setting is not None:
                readback = self._write_setpoint(ctx, mode, *setting)
            if self._on_for is not None and self._on_for == ctx.authority.session:
                ctx.note(
                    f"{INPUT} was off when the setting changed. This session had turned"
                    " it on earlier."
                )
            return ConfigureResult(mode=mode, setpoint=readback, input="off")

    @tool(name="configure", title="Configure the load", effect=Effect.CONFIGURE)
    async def configure(
        self, call: CallContext, args: ConfigureArgs
    ) -> ConfigureResult:
        """Change the load's setting, even while it is drawing if approved.
        With the input off, give mode, setpoint or both, and the mode changes first.
        With it on, the mode can't change, and the setting can change only inside what
        the user approved for this session. Use a plain decimal in amps (cc), volts
        (cv), ohms (cr) or watts (cp). Each change is read back, and input is as read
        after a live change. The load can still take about half a second to shut off,
        so check its status a second later. Taking remote control can interrupt someone
        at the panel."""
        if args.mode is None and args.setpoint is None:
            raise ToolError("Give mode, setpoint or both.")
        unit = self.unit.name
        return await call.app.workers[unit].submit(
            lambda ctx: self._configure(ctx, args, call.app.arming),
            label=f"{unit}_configure",
            authority=call.authority,
            writes=True,
            deadline_s=self.call_s,
        )

    # Turning on

    def _timer_problem(self) -> str | None:
        """Why no turn-on runs: with no timer loop, nothing would turn the input off
        at its deadline."""
        unit = self.unit.name
        if self.timer is None:
            return (
                f"{unit}'s service timer isn't running. Restart the Beamfind service."
            )
        if self.timer.is_stopped():
            return (
                f"{unit}'s service timer has stopped, so the input can't be turned on"
                f" until the service restarts. Check that it is off with {unit}_input_off"
                " or bench_safe first, then use bench_restart."
            )
        return None

    @contextmanager
    def _energizing(
        self,
        ctx: SequenceContext,
        what: Literal["levels", "input"],
        *,
        putting_back: bool = False,
    ) -> Iterator[None]:
        """Let the family send one of the commands that it otherwise refuses. Only a
        sequence that has committed gets it, and the one that puts the levels back, which
        a turn-on's intent has on record (``put_changes_back``)."""
        if ctx.op_id is None and not (putting_back and what == "levels"):
            raise Refused(f"{what} can be sent only after this call's commit")
        self.energizing = what
        try:
            yield
        finally:
            self.energizing = None

    def _send_on(self, ctx: SequenceContext) -> None:
        """The one way to turn the input on, once. ``ctx.send`` doesn't itself refuse
        an energizing command that was never committed, so ``_energizing`` does."""
        with self._energizing(ctx, "input"):
            self.send_on(ctx)

    def _notes_for(
        self,
        mode: Mode,
        setpoint: float,
        levels: Levels,
        timer_s: float | str,
        changes: Mapping[str, Change],
    ) -> list[str]:
        return input_on_notes(
            self._rated(),
            self.policy(INPUT),
            mode,
            setpoint,
            levels,
            timer_s,
            allowed=self._allowed(mode, levels),
            trip_time=self.trip_time,
            at_level=self.trips_at_level,
            holds=self.holds,
            amps_hold_in=self.amps_hold_in,
            amps_doubt=self.amps_doubt(levels.amps),
            own_levels=self._own_levels(changes),
        )

    def _changes(
        self, held: Mapping[str, float | None], levels: Levels
    ) -> dict[str, Change]:
        """What a turn-on with these levels changes of the load's own settings."""
        before, after = self._own_before(held), self.changed_to(levels)
        return {name: Change(before[name], value) for name, value in after.items()}

    def _ready_to_turn_on(self, ctx: SequenceContext, args: InputOnArgs) -> TurnOn:
        """Read everything that the approval depends on, and refuse what it doesn't
        allow. Nothing the call asks for is sent here. The input is read last."""
        unit = self.unit.name
        self._refuse_not_off(self._checked)
        if problem := self._timer_problem():
            raise ToolError(problem, unit=unit)
        self._refuse_above_rating()
        levels = self._levels(args.max_volts, args.max_amps)
        setpoint, step = self._approved_setpoint(args.mode, args.setpoint, levels)
        if problem := self._panel_problem(ctx):
            raise ToolError(f"{problem} {NOT_SENT}", unit=unit)
        sample = self.read_measurements(ctx)
        if sample is None:
            raise ToolError(NO_VOLTAGE, unit=unit, next_step=self._check())
        self._record_trips(ctx, sample.trip_flags)
        if problem := shutoff_problem(sample.trip_flags):
            raise ToolError(problem, unit=unit)
        if problem := source_problem(self._rated(), levels, sample.volts):
            raise ToolError(
                problem, unit=unit, next_step=f"{unit}_preview_input_on proposes one"
            )
        changes = self._changes(self.read_changed(ctx), levels)
        notes = self._notes_for(args.mode, setpoint, levels, args.timer_s, changes)
        shown = json.dumps(notes, ensure_ascii=False)
        mismatch = (
            "notes must be these lines, word for word and in this order, which the"
            f" user sees in the prompt: {shown}"
        )
        if problem := checked_text_problem(args.notes, notes, mismatch=mismatch):
            raise ToolError(
                problem, next_step=f"copy them from {unit}_preview_input_on"
            )
        live, local = self._ask(ctx)
        if local:
            self._report_local(ctx)
            self._refuse_taken_back(ctx)
        if self._heard_reply(ctx):
            live = "unknown"
            self._record(ctx, live)
        self._refuse_not_off(live)
        try:
            # The one reading of the clock: the timer's deadline, the cover's and the
            # check right before the turn-on.
            plan = self.timer.plan([INPUT], args.timer_s)
        except TimerStopped:
            raise ToolError(self._timer_problem(), unit=unit) from None
        return TurnOn(args.mode, setpoint, step, levels, plan, changes)

    def _refuse_not_off(self, live: OutputState | None) -> None:
        if live == "on":
            unit = self.unit.name
            raise ToolError(
                f"{unit} {INPUT} is already on. Nothing was changed.",
                unit=unit,
                next_step=(
                    f"check {unit}_status for this session's approval before using"
                    f" {unit}_configure. To start again, use {unit}_input_off first"
                ),
            )
        self._require_off(live)

    def _set_up_and_send(
        self, ctx: SequenceContext, on: TurnOn, change: ApprovedChange
    ) -> Levels | FailedRaise:
        """After the commit: the mode first, since a load can drop a setpoint for
        another mode, then the setpoint, the trip levels and the turn-on. With
        ``limits_first`` the trip levels go out before the setpoint, and are read back
        behind it. A waiting turn-off goes before each of them, and before each
        read-back, which can take a while. Return the levels as read back, or the
        failure if the turn-on never went out."""
        sending = False
        next_step = f"{self.unit.name}_preview_input_on proposes a new call"
        try:
            with ctx.optional_io([]):
                self._write_mode(ctx, on.mode)
                if self.limits_first:
                    self.changed.begin(on.changes)
                    self._send_levels(ctx, on.levels)
                    self.check_set(ctx, "shutoff setting")
                self._write_setpoint(ctx, on.mode, on.setpoint, on.step)
                if self.limits_first:
                    levels = self._read_back_levels(ctx, on.levels)
                else:
                    self.changed.begin(on.changes)
                    levels = self._write_levels(ctx, on.levels)
                if self.looks_last:
                    self._look_last(ctx, on.levels)
                # The paced writes since the commit took a while. ``optional_io`` adds
                # one more check, for a turn-off that is waiting or a stop that ran.
                why = change.stop_line(
                    "the timer's deadline passed",
                    "the service timer stopped",
                    SEND_WAIT_S,
                )
                if not why:
                    self._record(ctx, "unknown")  # it may be on from here
                    sending = True
                    self._send_on(ctx)
                    return levels
        # Each of these was raised before the command it stopped went out.
        except TurnOffFirst:
            why = "a turn-off was waiting"
        except ToolError as error:
            why, next_step = error.what, error.next_step or next_step
        except (Refused, NotSent) as error:
            why = str(error)
        except TransportError as error:
            if sending:
                raise self._lost_after_on(error) from error
            error.add_note("The turn-on was never sent.")
            raise
        sent = list(self._sent)
        earlier = (
            f"Earlier settings sent were {', '.join(sent)}."
            if sent
            else "No settings were sent."
        )
        what = f"{NOT_SENT} {_sentence(why)} {earlier}"
        if not ctx.turn_off_waiting:
            what += self._read_after_failure(ctx, what)
        change.outcome("failed", {"reason": why, "sent": sent})
        return FailedRaise(ToolError(what, unit=self.unit.name, next_step=next_step))

    def _look_last(self, ctx: SequenceContext, levels: Levels) -> None:
        """The input right before the turn-on, and by the same reply what else would have
        refused it before the commit."""
        live, _ = self._ask(ctx)
        if live != "off":
            raise ToolError(f"{INPUT} read {live} right before it.")
        if sample := self._beside:
            problem = shutoff_problem(sample.trip_flags)
            problem = problem or source_problem(self._rated(), levels, sample.volts)
            if problem:
                raise ToolError(problem)

    def _read_after_failure(self, ctx: SequenceContext, what: str) -> str:
        """The input has been unknown since the commit. Read it once, so that an
        ordinary failure doesn't leave it so, and say if it isn't off."""
        try:
            live, local = self._ask(ctx)
        except TransportError as error:
            error.add_note(what)
            raise
        if local:
            self._report_local(ctx)
        if live == "off":
            return ""
        off = f"{self.unit.name}_input_off"
        if live == "unknown":
            return f" {INPUT} may be on. Use {off}."
        return f" {INPUT} now reads {live}. Turn it off with {off}."

    def _lost_after_on(self, error: TransportError) -> ToolError:
        return ToolError(
            f"{INPUT} may be on. The link failed during turn-on, so Beamfind couldn't"
            f" confirm it. ({described(error)})",
            unit=self.unit.name,
            next_step=f"turn it off with {self.unit.name}_input_off",
        )

    def _confirm_on(
        self,
        ctx: SequenceContext,
        on: TurnOn,
        levels: Levels,
        change: ApprovedChange,
    ) -> InputOnResult:
        """Read what the turn-on did, and say how it settles. Only a reading of on
        leaves a cover and is done, and not beside a trip flag: a change to a tripped
        load has crashed one (the bench), and its earlier timers still stand. A flag in
        either reply counts, and the latest reply that has the input says what it is."""
        # An off reading takes it away.
        ctx.unit.turned_on_by = {INPUT: change.op_id}
        self._on_for = ctx.authority.session
        try:
            _, local = self._ask(ctx)
            first = self._beside
            sample = None if ctx.turn_off_waiting else self.read_measurements(ctx)
            live = self._last_read(ctx)
            tripped = self._note_trips(ctx, sample, " at turn-on")
            if tripped := tripped or self._note_trips(ctx, first, " at turn-on"):
                live, local = self._wait_for_off(ctx, live, local)
        except TransportError as error:
            raise self._lost_after_on(error) from error
        if local:
            self._report_local(ctx)
        if self._heard_reply(ctx):
            live = "unknown"
            self._record(ctx, live)
        result = InputOnResult(
            op_id=change.op_id,
            outputs={INPUT: live},
            mode=on.mode,
            setpoint=on.setpoint,
            levels=asdict(levels),
            timer_s=on.plan.timer_s,
            deadline=clock_text(on.plan.deadline_wall),
        )
        if sample is not None:
            result.readings = sample.values()
        done = live == "on" and not tripped
        if done:
            approved = Approved(on.mode, levels)
            self._cover_book().covers[INPUT] = change.cover(INPUT, approved)
            self._note_holding(ctx, sample, asdict(levels))
        self._note_reading(ctx, live, "turn-on", tripped=bool(tripped))
        if tripped:
            ctx.note("The approval has ended.")
        # Done would drop an earlier timer, and with it a turn-off it has queued.
        status = "done" if done and not ctx.turn_off_waiting else "unknown"
        change.outcome(status, {"outputs": result.outputs})
        return result

    def _wait_for_off(
        self, ctx: SequenceContext, live: OutputState, local: bool
    ) -> tuple[OutputState, bool]:
        """After a trip flag has read set, read the input again until it reads off, for
        up to ``off_lag_s``: by then the current has stopped, but the load goes on
        answering on. Return what ``_ask`` last did. A waiting turn-off ends this,
        between two readings too."""
        end = ctx.clock() + self.off_lag_s
        while live != "off" and not local and ctx.clock() < end:
            due = min(ctx.clock() + OFF_READ_S, end)
            while (left := due - ctx.clock()) > 0:
                if ctx.turn_off_waiting:
                    return live, local
                self.sleep(min(STOP_LOOK_S, left))
            try:
                with ctx.optional_io([]):
                    live, local = self._ask(ctx)
            except TurnOffFirst:
                self._record(ctx, live)
                break
        return live, local

    def _note_reading(
        self, ctx: SequenceContext, live: OutputState, after: str, *, tripped: bool
    ) -> None:
        """Say what the input reads after a turn-on or a change, unless it is on as it
        should be."""
        unit = self.unit.name
        if live == "off":
            maybe = f" The load may have shut itself off at once: check {unit}_status."
            ctx.note(f"{INPUT} reads off after the {after}.{'' if tripped else maybe}")
        elif live == "on" and tripped:
            ctx.note(f"{INPUT} still reads on after the {after}.")
        elif live == "unknown":
            ctx.note(
                f"{INPUT} is unknown after the {after} and may be on. Turn it off with"
                f" {unit}_input_off."
            )

    def _input_on(
        self, ctx: SequenceContext, args: InputOnArgs
    ) -> InputOnResult | FailedRaise:
        """Check, commit, start the timer, set the load up, turn the input on, read it.

        The timer settles as "failed", which drops it, only if the turn-on never went
        out. Anything raised after the commit is journaled as unknown, so a failure
        that is known is returned instead (``FailedRaise``)."""
        with ApprovedChange(ctx, self.timer) as change, self._sequence(ctx, "change"):
            try:
                with ctx.optional_io([]):
                    on = self._ready_to_turn_on(ctx, args)
            except TurnOffFirst:
                raise ToolError(
                    f"A turn-off is waiting. {NOT_SENT}",
                    next_step=AFTER_STOP,
                ) from None
            identity = ctx.unit.identity
            assert identity is not None
            detail = {
                "mode": on.mode,
                "setpoint": on.setpoint,
                "levels": asdict(on.levels),
                "changes": on.changes,
                "timer_s": args.timer_s,
                "serial": self.unit.known_as,
            }
            envelope = ChannelLimit(volts=on.levels.volts, amps=on.levels.amps)
            change.commit(on.plan, detail, {INPUT: envelope})
            self._record(ctx, "unknown")  # until it is read again
            levels = self._set_up_and_send(ctx, on, change)
            if isinstance(levels, FailedRaise):
                return levels
            return self._confirm_on(ctx, on, levels, change)

    # The preview

    def _session_grant(self, call: CallContext) -> tuple[ChannelLimit, float] | None:
        """This session's grant on this load, if one is in force, and its seconds
        left, infinite with no time limit."""
        session = call.authority.session
        grant = call.app.arming.active(session) if session else None
        bounds = grant.envelope.get(self.unit.name, {}).get(INPUT) if grant else None
        if not isinstance(bounds, ChannelLimit):
            return None
        return bounds, grant.expires_monotonic - call.app.monotonic()

    def _preview_terms(
        self,
        call: CallContext,
        args: PreviewInputOnArgs,
        notes: list[str],
        blocked: list[str],
    ) -> tuple[ChannelLimit | None, float | str]:
        """What a grant leaves for the proposal: its volts and amps, and its time."""
        timer_s = args.timer_s
        if timer_s is None:
            timer_s = max(MIN_TIMER_S, self.unit.timer_default_s or DEFAULT_TIMER_S)
        grant = self._session_grant(call)
        if grant is None:
            notes.append(
                "No active grant covers this load. The call goes through Claude Code's"
                " prompt."
            )
            return (args.grant or {}).get(INPUT), timer_s
        bounds, left = grant
        if left == inf:
            if timer_s == "none":
                notes.append(NO_TIMER_UNDER_GRANT)
            return bounds, timer_s
        most = floor(left - GRANT_SLACK_S)
        if most < MIN_TIMER_S:
            blocked.append(
                f"This grant has {floor(left)} s left. With {GRANT_SLACK_S} s set aside"
                f" for the next calls, the shortest timer of {MIN_TIMER_S:g} s doesn't"
                " fit. Request a new grant with bench_arm and preview again."
            )
        elif timer_s == "none" or timer_s > most:
            notes.append(
                f"The preview suggests {most} s, setting aside {GRANT_SLACK_S} s before"
                " the grant expires."
            )
            timer_s = most
        return bounds, timer_s

    def _proposed_levels(
        self,
        args: PreviewInputOnArgs,
        mode: Mode,
        value: float,
        source: float,
        grant: ChannelLimit | None,
        notes: list[str],
    ) -> Levels:
        """The envelope asked for, or a margin over what the source and the setpoint
        imply, within the bench limits and a grant."""
        row, limits = self._rated(), self.ceilings(INPUT)
        implied = {
            "volts": proposed_volts(source),
            "amps": proposed_amps(row, mode, value, source),
        }
        if args.max_volts is None and implied["volts"] is None:
            # The amps too, where nothing implies them. A grant that holds them has its
            # own line.
            free = args.max_amps is None and implied["amps"] is None
            held = grant is not None and grant.amps < limits.amps
            also = " and max_amps" if free and not held else ""
            notes.append(
                f"The source reads {_exact(source)} V, below {SOURCE_V} V. The preview"
                f" uses the highest allowed max_volts{also}."
            )
        chosen = {"volts": args.max_volts, "amps": args.max_amps}
        for quantity, asked in chosen.items():
            if asked is None:
                limit = getattr(limits, quantity)
                chosen[quantity] = clipped(row, quantity, limit, implied[quantity])
            if grant is not None and getattr(grant, quantity) < chosen[quantity]:
                chosen[quantity] = getattr(grant, quantity)
                held = with_symbol(quantity, chosen[quantity])
                notes.append(f"The grant holds max_{quantity} to {held}.")
        return self._levels(chosen["volts"], chosen["amps"])

    def _proposal(
        self,
        call: CallContext,
        args: PreviewInputOnArgs,
        mode: Mode,
        setpoint: Setpoint,
        sample: Measurements,
        held: Mapping[str, float | None],
        notes: list[str],
        blocked: list[str],
    ) -> InputOnArgs:
        """The call to make for these readings, each value at the load's step. Raise
        for one that ``input_on`` would refuse."""
        self._refuse_above_rating()
        grant, timer_s = self._preview_terms(call, args, notes, blocked)
        if sample.volts is None:
            raise ToolError(NO_VOLTAGE)
        value, _ = self._checked_setpoint(mode, setpoint)
        levels = self._proposed_levels(args, mode, value, sample.volts, grant, notes)
        self._approved_setpoint(mode, value, levels, grant=grant)
        if problem := source_problem(self._rated(), levels, sample.volts):
            raise ToolError(problem)
        tight = tight_amps_note(self._rated(), mode, value, sample.volts, levels.amps)
        if tight and "amps" not in self.holds:
            notes.append(tight)
        return InputOnArgs(
            mode=mode,
            setpoint=value,
            max_volts=levels.volts,
            max_amps=levels.amps,
            timer_s=timer_s,
            notes=self._notes_for(
                mode, value, levels, timer_s, self._changes(held, levels)
            ),
        )

    def _preview(
        self, ctx: SequenceContext, call: CallContext, args: PreviewInputOnArgs
    ) -> PreviewInputOnResult:
        result = PreviewInputOnResult(arguments=None, blocked=[])
        blocked = result.blocked
        why = self.read_problem()
        if ctx.remote_hold() == "taken_back":  # before anything takes remote
            why = PANEL_HAS_CONTROL
        if why is not None:
            blocked.append(why)
            return result
        with self._sequence(ctx, "read"):
            if ctx.remote_hold() == "taken_back":
                blocked.append(PANEL_HAS_CONTROL)
                return result
            try:
                with ctx.optional_io([]):
                    mode = args.mode or self.read_mode(ctx)
                    setpoint = args.setpoint
                    if setpoint is None and mode is not None:
                        setpoint = self.read_setpoint(ctx, mode)
                    problem = self._panel_problem(ctx)
                    sample = self.read_measurements(ctx)
                    held = self.read_changed(ctx)
                    live, _ = self._ask(ctx)
            except TurnOffFirst:
                raise ToolError(
                    "A turn-off is waiting. The preview was interrupted.",
                    next_step=AFTER_STOP,
                ) from None
        if self._heard_reply(ctx):
            self._record(ctx, "unknown")
            blocked.append("An unexpected reply made the readings uncertain.")
            return result
        try:
            self._refuse_not_off(live)
        except ToolError as error:
            blocked.append(_with_way(error))
        blocked.extend(filter(None, (problem, self._timer_problem())))
        if mode is None or setpoint is None:
            blocked.append(
                "The mode or its setting couldn't be read. Give mode and setpoint."
            )
        if sample is None:
            blocked.append(NO_VOLTAGE)
            return result
        result.readings = sample.values()
        self._record_trips(ctx, sample.trip_flags)
        blocked.extend(filter(None, [shutoff_problem(sample.trip_flags)]))
        if mode is None or setpoint is None:
            return result
        try:
            proposal = self._proposal(
                call, args, mode, setpoint, sample, held, result.notes, blocked
            )
        except ToolError as error:
            blocked.append(_with_way(error))
        else:
            result.arguments = None if blocked else proposal
        return result

    def _checked_grant(self, grant: Mapping[str, ChannelLimit]) -> list[str]:
        """The notes bench_arm will require for a proposed grant, checked as it checks
        them."""
        if set(grant) != {INPUT}:
            raise ToolError(f"A grant on {self.unit.name} names {INPUT}, and only it.")
        limits = self.ceilings(INPUT)
        for field in ("volts", "amps"):
            wanted, most = getattr(grant[INPUT], field), getattr(limits, field)
            if wanted > most:
                raise ToolError(
                    f"bench_arm would refuse this grant: {_exact(wanted)} {field} is"
                    f" above the bench limit of {_exact(most)}."
                )
        return self.grant_notes(grant)

    @tool(
        name="preview_input_on",
        title="Preview turning on the load's input",
        effect=Effect.PASSIVE,
    )
    async def preview_input_on(
        self, call: CallContext, args: PreviewInputOnArgs
    ) -> PreviewInputOnResult:
        """Preview turning the load on without changing its settings.
        Copy arguments exactly to input_on, or see blocked if there are none. Left
        out, max_volts and max_amps get a margin over what the source and the setting
        imply, within the bench limits and this session's grant. Give grant, such as
        {"INPUT": {"volts": 6, "amps": 0.25}}, for the notes that bench_arm needs.
        Reading takes remote control, which can interrupt someone at the panel."""
        unit = self.unit.name
        result = await call.app.workers[unit].submit(
            lambda ctx: self._preview(ctx, call, args),
            label=f"{unit}_preview_input_on",
            authority=call.authority,
            writes=False,
            deadline_s=self.call_s,
        )
        if args.grant is not None:  # by now the load has been identified
            result.grant_notes = self._checked_grant(args.grant)
        return result

    @tool(name="input_on", title="Turn on the load's input", effect=Effect.ENERGIZE)
    async def input_on(self, call: CallContext, args: InputOnArgs) -> InputOnResult:
        """Turn on the load and allow this session to change its setting within the approved range.
        Copy every argument from preview_input_on. The input must read off. A load that
        shut itself off must be switched off and on at its power switch first. max_volts
        and max_amps become the load's own shutoff settings, and so does their product
        in watts, or the bench limit if that is lower. If the notes say that it holds
        at a setting, it doesn't shut off there. Current can rise higher before the
        load shuts off. Beamfind starts any timer before setup and tries to turn
        the input off at the deadline. A normal service shutdown tries to stop a timed
        load early. Check status a second after turn-on. Taking remote control can
        interrupt someone at the panel."""
        unit = self.unit.name
        result = await call.app.workers[unit].submit(
            lambda ctx: self._input_on(ctx, args),
            label=f"{unit}_input_on",
            authority=call.authority,
            writes=True,
            deadline_s=30,
        )
        return settled(result)

    # Limits changes

    def _check_limits_access(self, ctx: SequenceContext) -> None:
        # Turning the input off cannot give Beamfind control of the panel.
        if ctx.remote_hold() == "taken_back":
            self._refuse_taken_back(ctx, for_limits=True)

    def _lower_policies(self, limits: LimitTables) -> tuple[Policies, Policies]:
        return lower_policies(self, limits, LIMITS_WORDS)

    def _check_lower(self, ctx: SequenceContext, policy: ChannelPolicy) -> None:
        """Off, the next turn-on sets protection. On, each level must already fit."""
        unit = self.unit.name
        if problem := self.read_problem():
            self._record(ctx, "unknown")
            raise ToolError(problem, unit=unit)
        try:
            with self._sequence(ctx, "read"), ctx.optional_io([]):
                live = self._read_in_frame(ctx)
                # The takeover check itself may have found the load in local.
                self._check_limits_access(ctx)
                if live == "on":
                    levels = self.read_levels(ctx)
        except TurnOffFirst:
            raise ToolError(
                "A turn-off is waiting. The limits are unchanged.",
                next_step=AFTER_STOP,
            ) from None
        except TransportError as e:
            e.add_note(
                f"Use {unit}_input_off to turn the input off before lowering limits."
            )
            raise
        if self._heard_reply(ctx):
            self._record(ctx, "unknown")
            live = "unknown"
        if live != "on":
            self._require_off(live)
            return
        for field, level in levels.items():
            self._record_level(ctx, field, level)
        if problems := level_problems(levels, policy, self._rated()):
            raise ToolError(
                f"{unit} {INPUT} is on. " + " ".join(problems),
                next_step=f"Turn the input off with {unit}_input_off first.",
            )

    def _note_limits(self, ctx: SequenceContext) -> None:
        ctx.note(f"Limits in force for {self.unit.name} {self.limit_lines()[0]}.")

    def _lower(
        self, ctx: SequenceContext, call: CallContext, args: LowerArgs
    ) -> LoadLimitsResult:
        def read() -> tuple[Policies, Policies, str]:
            self._check_limits_access(ctx)
            before, after = self._lower_policies(args.limits)
            change = self._change_line(before, after)
            self._check_lower(ctx, after[INPUT])
            return before, after, change

        failed = partial(self._note_limits, ctx)
        return lower_limits(ctx, call, read, result=LoadLimitsResult, failed=failed)

    @tool(name="limits_lower", title="Lower the load's limits", effect=Effect.CONFIGURE)
    async def limits_lower(
        self, call: CallContext, args: LowerArgs
    ) -> LoadLimitsResult:
        """Lower the bench limits for the load and end grants covering it.
        This updates the bench file, and Beamfind uses the new limits at once. For
        INPUT give only the volts, amps or watts to lower. A number can replace "none".
        The input must read off, or read on with all its shutoff settings within the
        new limits. Reading takes remote control, which can interrupt someone at the
        panel."""
        self._rated()
        unit = self.unit.name
        return await call.app.workers[unit].submit(
            lambda ctx: self._lower(ctx, call, args),
            label=f"{unit}_limits_lower",
            authority=call.authority,
            writes=True,
            outlives_stops=True,
            deadline_s=30,
        )

    def _recheck_identity(self, ctx: SequenceContext, identity: Identity) -> bool:
        """Keep the last input reading, and the cover, only across a clean check on the
        same link."""
        state = ctx.unit
        with self._sequence(ctx, "query"):
            # On a held load the takeover check just read the input. On a load
            # in local we have only the previous reading and its original time.
            snapshot, observed = state.snapshot, state.snapshot_at
            generation = state.generation
            cover = self._cover_book().covers.get(INPUT)
            current = self.identify(ctx)
        if (
            self._heard_reply(ctx)
            or current != identity
            or state.generation != generation
        ):
            return False
        if cover is not None:
            self._cover_book().covers[INPUT] = cover
        if snapshot is not None:
            state.snapshot, state.snapshot_at = snapshot, observed
            self._found_on_notice(ctx, snapshot["channels"][INPUT]["live"])
        return True

    def _raise(
        self, ctx: SequenceContext, call: CallContext, args: RaiseArgs
    ) -> LoadLimitsResult | FailedRaise:
        unit, identity = self.unit.name, ctx.unit.identity

        def check(before: Policies, after: Policies) -> CheckedRaise:
            change = self._change_line(before, after)
            if args.change != change:
                raise ToolError(
                    f"Copy the change line exactly from {unit}_status. Expected {change}"
                )

            def recheck() -> str | None:
                if not self._recheck_identity(ctx, identity):
                    return (
                        "The load's identity changed or is uncertain."
                        f" Read {unit}_status with the proposed limits again."
                    )
                if before != {INPUT: self.policy(INPUT)}:
                    return (
                        f"Current limits for {unit} {self.limit_lines()[0]}."
                        " The limits changed while Beamfind was checking this call."
                        f" Read {unit}_status with the proposed limits again."
                    )
                return None

            return CheckedRaise(change, recheck)

        self._check_limits_access(ctx)
        return raise_limits(
            self,
            ctx,
            call,
            (args.before, args.after),
            LIMITS_WORDS,
            check,
            result=LoadLimitsResult,
            failed=partial(self._note_limits, ctx),
        )

    @tool(
        name="limits_raise",
        title="Raise the load's limits",
        effect=Effect.ENERGIZE,
        armable=False,
    )
    async def limits_raise(
        self, call: CallContext, args: RaiseArgs
    ) -> LoadLimitsResult:
        """Raise the bench limits for the load. Existing shutoff settings stay unchanged.
        Each raise needs prompt approval. It updates the bench file, and Beamfind uses
        the new limits at once. Give volts, amps and watts for INPUT in before and
        after. Use "none" for the model's rating. Copy change exactly from status with
        the proposed after. That preview takes remote control, which can interrupt
        someone at the panel. Lower limits separately."""
        self._rated()
        unit = self.unit.name
        result = await call.app.workers[unit].submit(
            lambda ctx: self._raise(ctx, call, args),
            label=f"{unit}_limits_raise",
            authority=call.authority,
            writes=True,
            deadline_s=30,
        )
        return settled(result)
