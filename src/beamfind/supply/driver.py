"""The supply class: its tools, the order of what they send, and every turn-off. A family
supplies the commands (``SupplyHooks``).

Each output has one switch, or all share one (``one_switch``), and somebody can press its
key at any moment. So a reading covers every output or leaves the others unknown, and off is
only what read off."""

import json
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext, suppress
from dataclasses import replace
from decimal import Decimal
from itertools import chain
from pathlib import Path
from typing import Any, ClassVar

from beamfind.approval_text import checked_text_problem
from beamfind.config import ChannelLimit, ConfigError, UnitConfig
from beamfind.effects import Effect
from beamfind.instruments.base import (
    IDN_ENTRY,
    CallContext,
    Driver,
    OutputState,
    SafeReport,
    ToolError,
    TurnOffArgs,
    check_hooks,
    check_kept,
    equipment_class,
    inherits,
    live_in,
    own_methods,
    tool,
    tool_effects,
)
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
from beamfind.limits import NONE, ChannelPolicy, LimitsError, classify, lower_to_rating
from beamfind.output import readings as output_readings
from beamfind.output.approved import ApprovedChange
from beamfind.service_timer import (
    OffMark,
    TimerBook,
    TimerHooks,
    TimerStopped,
    _clock_text,
)
from beamfind.supply.approval import (
    SHUTOFFS,
    Ready,
    at,
    exact,
    reads,
    shown,
    trip_line,
    turn_on_notes,
    turned_on_notes,
)
from beamfind.supply.base import TOOLS, SupplyDriver
from beamfind.supply.high_voltage import (
    crosses,
    high_voltage_refusal,
    high_voltage_text,
)
from beamfind.supply.hooks import SupplyHooks, SupplyWords
from beamfind.supply.limits import (
    LIMITS_WORDS,
    SUPPLY_LIMITS,
    SupplyModelRow,
    above_rating,
    change_line,
    resolved,
    unlimited,
)
from beamfind.supply.types import (
    MIN_TIMER_S,
    ConfigureArgs,
    ConfigureResult,
    Expect,
    LimitTables,
    LowerArgs,
    Measured,
    OutputOnArgs,
    OutputOnResult,
    OutputStatus,
    PreviewOnArgs,
    PreviewOnResult,
    Quantity,
    RaiseArgs,
    SetLiveArgs,
    StatusArgs,
    SupplyLimitsResult,
    SupplyStatus,
    Trip,
)
from beamfind.supply.voltage import at_limit_line, voltage_line, voltage_unread
from beamfind.transports.base import AmbiguousIO, NotSent, TransportError
from beamfind.transports.open import kinds_of
from beamfind.words import listed
from beamfind.workers import (
    Refused,
    SequenceContext,
    TurnOffFirst,
    UnitState,
)

# Deadlines for a slow supply: every reading there is, and all that a stop sends.
READ_S = 60.0
# untested: dp800-answer-time
OWN_PORT_S = 30.0  # after the Yes: what a turn-on reads first can take over 15 s
TURN_OFF_S = 30.0
ERRORS_MAX = 25  # the most that a call takes from a supply's list
# What to say of something that can move an output by itself, by how it read.
# Why no ON and no live change goes out any more (``ApprovedChange.stop_line``).
TIMER_GONE = "The timer's deadline passed.", "The service timer stopped."
# Raised before the command they stopped went out.
NOT_SENT = (TurnOffFirst, ToolError, Refused, NotSent)
MOVES = {"on": "is on", "unknown": "couldn't be read"}
TURNS_ON = {"on": "is on and", "unknown": "couldn't be read. If it's on, it"}


def _check_said(cls: type[SupplyHooks]) -> None:
    """Refuse a family that forgot what only it can say, or that nobody could read."""
    own = (text for text in (cls.no_clear, cls.keys_return) if text is not None)
    texts = [*cls.words, *own]
    for which, why in (cls.no_level, cls.unreadable):
        texts += [why] if which else []
    for text in texts:
        plain = text.replace("{output}", "") if isinstance(text, str) else ""
        if not plain.strip() or {*"{}"} & {*plain}:
            raise TypeError(f"not a text with no brace but {{output}}: {text!r}")
    readable = SHUTOFFS.keys() - {*cls.unreadable.which}
    for needed, hook, instead in (
        (readable, "read_trips", "unreadable"),
        (readable - {*cls.no_level.which}, "write_trip", "no_level"),
        (readable and cls.no_clear is None, "clear_trip", "no_clear"),
    ):
        if needed and inherits(cls, SupplyHooks, hook):
            raise TypeError(f"implement {hook}, or say in {instead} why not")
    if not readable and (cls.trip_reads_on or cls.no_clear is not None):
        raise TypeError("trip_reads_on and no_clear need a trip that can be read")


def _lines(found: Mapping[str, OutputState], words: Mapping[str, str]) -> list[str]:
    return [f"{what} {words[live]}" for what, live in found.items() if live != "off"]


@equipment_class
class SeparateSwitchSupply(SupplyHooks, SupplyDriver):
    """A bench supply with a switch for each output, or one for all (``one_switch``).

    After a lost reply the worker opens the link again for a stop and asks who it is
    (``InstrumentWorker._reopens``), so this class has no recovery of its own."""

    models: ClassVar[tuple[SupplyModelRow, ...]]
    instrument_label = "supply"
    switches = "separate"
    limits_model = SUPPLY_LIMITS
    reopens_after_lost_reply = True  # on any link, and for a confirmed model too
    over_network = True  # shown by tests/test_behind_adapter.py

    timer: TimerBook | None = None
    # The model identified last. It outlives the connection: the limits go by it.
    row: SupplyModelRow | None = None
    # The connection ``on_connect`` ran on. Before that, nothing gives the panel back.
    _set_up: int | None = None
    # The first reply of the wrong form in this sequence, in words (``misread``).
    _odd: str | None = None
    # The outputs that this write changes, or none for all of them (``_changing``).
    _changes: Sequence[str] = ()
    # Whether what a stop could do without (``_look_further``) began and never all came,
    # or got an odd answer. A write or a full status that reads it all clears this.
    _unanswered = False

    @classmethod
    def check_class(cls) -> None:
        by_usb = "usbtmc" in kinds_of(cls)
        if by_usb and cls.no_class_requests is None:
            raise TypeError("set no_class_requests, since the class has no recovery")
        if (cls.local_key is None) is (cls.keys_return is None):
            raise TypeError(
                "set local_key or keys_return: how a person gets the keys back"
            )
        if not all(isinstance(row, SupplyModelRow) for row in cls.models):
            raise TypeError("models must contain SupplyModelRow entries")
        if inherits(cls, Driver, "check_wire"):
            raise TypeError("implement check_wire, to refuse what a model lacks")
        optional = "restarters", "read_trips", "write_trip", "clear_trip", "why_unknown"
        optional += ("refuses", "caution")
        check_hooks(cls, SupplyHooks, (*SupplyHooks.__abstractmethods__, *optional))
        check_kept(
            cls,
            SeparateSwitchSupply,
            own_methods(SeparateSwitchSupply),
            "which belongs to the supply class: a family doesn't change it",
        )
        if tool_effects(cls) != TOOLS:
            raise TypeError("the supply class declares all supply tools")
        if cls.limits_model is not SUPPLY_LIMITS:
            raise TypeError("a separate-switch supply keeps SUPPLY_LIMITS, both caps")
        if not isinstance(cls.words, SupplyWords):
            raise TypeError("set words, what holds for this family alone (SupplyWords)")
        _check_said(cls)

    # Limits. A turn-off never reads them.

    def validate_unit(self, unit: UnitConfig) -> None:
        wanted = [row.channels for row in self.models if row.supported]
        if unit.limits.keys() not in map(set, wanted):
            layouts = ", or ".join(dict.fromkeys(map(listed, wanted)))
            raise ConfigError(
                f"Supply {unit.name} needs limits for {layouts}. You supplied"
                f" {listed(unit.limits) or 'none'}."
            )
        for output in unit.limits:
            try:
                problem = self.check_policy(output, self._read_policy(unit, output))
            except LimitsError as e:
                problem = str(e)
            if problem is not None:
                raise ConfigError(f"units.{unit.name}.limits.{problem}")

    def row_problem(self, row: SupplyModelRow) -> str | None:
        if not row.supported:
            return f"Beamfind can't drive a {row.idn_model} yet"
        if set(row.channels) != self.unit.limits.keys():
            return (
                f"the bench file's limits name {listed(self.unit.limits)}, and a"
                f" {row.idn_model} has {listed(row.channels)}"
            )
        return None

    def check_policy(self, channel: str, policy: ChannelPolicy) -> str | None:
        """Only an identified supply's ratings are known. So what doesn't fit them may be in
        the file already, and that output isn't turned on. A new value must fit."""
        if problem := self._no_level_problem(channel, policy):
            return problem
        if self.row is None:
            return None
        if channel not in self.row.channels:
            return f"{channel}: a {self.row.idn_model} has no {channel}"
        return self._misfit(channel, policy, self.policy(channel))

    def limits_misfit(self, row: SupplyModelRow) -> str | None:
        """Only what's certain from the model. An option, read later, can lower the lowest
        level of a shutoff."""
        self.row = row
        for output in self.unit.limits:
            policy = self.policy(output)
            if problem := above_rating(output, policy, self.rated(output)):
                return problem
            for quantity, (_, unit) in SHUTOFFS.items():
                cap = f"supply_{quantity}_cap"
                if policy[cap] is True and policy[quantity] == 0:
                    return (
                        f"{output}.{quantity}: 0 {unit} is too low for the supply's own"
                        f" shutoff, which {cap} asks for"
                    )
        return None

    def _misfit(
        self, output: str, policy: ChannelPolicy, before: Mapping[str, Any]
    ) -> str | None:
        """What doesn't fit the model, but for what ``before`` has as well."""
        new = {name for name, value in policy.items() if before.get(name) != value}
        asked = {**policy, **{q: NONE for q in SHUTOFFS if q not in new}}
        found = [above_rating(output, asked, self.rated(output))]
        found += [
            self._cap_problem(output, quantity, policy)
            for quantity in SHUTOFFS
            if new & {quantity, f"supply_{quantity}_cap"}
        ]
        return next(filter(None, found), None)

    def _no_level_problem(self, output: str, table: Mapping[str, Any]) -> str | None:
        """Why these limits can't ask for a shutoff that has no level to set."""
        for which, why in (self.no_level, self.unreadable):
            for quantity in which:
                if table.get(cap := f"supply_{quantity}_cap") is True:
                    what = f"Beamfind can't set the supply's {SHUTOFFS[quantity][0]}"
                    return f"{output}.{cap}: {what}, since {why}"
        return None

    def _standing_lines(self) -> list[str]:
        """What a status and a turn-on's prompt say of this family each time."""
        which, why = self.unreadable
        names = listed([SHUTOFFS[quantity][0] for quantity in which])
        line = f"Beamfind can't set or read the supply's {names}, since {why}."
        keys = [] if self.keys_return is None else [self.keys_return]
        below = [o for o in self.unit.limits if self.row and self.rated(o).negative]
        signs = [
            f"{output}'s volts are given without their minus sign: 12 means -12 V."
            for output in below
        ]
        return [*keys, *([line] if which else []), *signs]

    def _cap_problem(
        self, output: str, quantity: Quantity, policy: ChannelPolicy
    ) -> str | None:
        """Why the supply's own shutoff can't be where ``policy`` asks for it: below its
        lowest level, or so low that no setting fits a step below it."""
        if (cap := self._cap(output, quantity, policy)) is None:
            return None
        rated, unit = self.rated(output), SHUTOFFS[quantity][1]
        least = max(rated.shutoffs[quantity].lowest, getattr(rated, f"{quantity}_step"))
        if cap >= least:
            return None
        return (
            f"{output}.{quantity}: {shown(policy[quantity])} {unit} is too low for the"
            f" supply's own shutoff, which supply_{quantity}_cap asks for. The lowest is"
            f" {least} {unit}"
        )

    def _cap(
        self, output: str, quantity: Quantity, policy: ChannelPolicy
    ) -> float | None:
        """The level that ``policy`` asks one of the supply's own shutoffs for, down to
        its step, or None if it doesn't ask."""
        if policy[f"supply_{quantity}_cap"] is not True:
            return None
        limit = exact(getattr(self.resolve(output, policy), quantity))
        step = self.rated(output).shutoffs[quantity].step
        return float(limit // step * step)

    def resolve(self, channel: str, policy: ChannelPolicy) -> ChannelLimit:
        """Never above the rating: the file's limits are older than the identity."""
        if self.row is None:
            unit = self.unit.name
            raise ToolError(
                f"Beamfind hasn't identified {unit} yet, so its ratings aren't known.",
                unit=unit,
                next_step=f"call {unit}_status, which identifies it",
            )
        rated = self.rated(channel)
        limit = resolved(policy, rated)
        volts, amps = min(limit.volts, rated.volts), min(limit.amps, rated.amps)
        return ChannelLimit(volts=volts, amps=amps)

    def _above_rating(self, output: str) -> tuple[str, str] | None:
        """Why ``output`` can't be turned on with the limit that the file has, and what to
        do about it."""
        policy, rated = self.policy(output), self.rated(output)
        rating = {"volts": rated.volts, "amps": rated.amps}
        if way := lower_to_rating(self.unit.name, output, policy, rating):
            line = above_rating(output, policy, rated)
            which = "no output can" if self.one_switch else f"{output} can't"
            return f"{line}, so {which} be turned on.", way
        return None

    def limit_notices(self) -> list[str]:
        found = self._standing_lines()
        for output in self.unit.limits if self.row else ():
            policy, rated = self.policy(output), self.rated(output)
            if line := unlimited(output, policy, rated):
                found.append(line)
            if above := self._above_rating(output):
                found.append(" ".join(above))
        return found

    # The connection and the panel

    def on_connect(self, ctx: SequenceContext) -> None:
        ctx.unit.connection_notes.extend(self.connected(ctx).first)
        self._set_up = ctx.unit.generation  # from now on ``hand_back`` follows
        ctx.edit_notices(lambda notices: [n for n in notices if n != self._in_remote()])
        self._read_outputs(ctx)

    def observe_reply(self, ctx: SequenceContext, entry_id: str, reply: str) -> None:
        if entry_id == IDN_ENTRY:
            self.row = ctx.unit.identity.row
        # untested: dp800-panel-back
        ctx.record_remote("unknown")  # any query may take the panel

    def hand_back(self, ctx: SequenceContext) -> None:
        """The last thing sent, since the next query takes the panel again."""
        self.release_panel(ctx)
        ctx.skip_error_collection()
        ctx.record_remote(self.left_in)

    def _give_back(self, ctx: SequenceContext) -> None:
        """End a sequence with the panel back, held or not, unless a turn-off waits. A
        panel that may be in remote makes bench_status call every output unknown."""
        ctx.skip_error_collection()
        if self._set_up == ctx.unit.generation and not ctx.turn_off_waiting:
            self.hand_back(ctx)

    def _in_remote(self) -> str:
        if self.keys_return is not None:
            return f"{self.unit.name}: {self.keys_return}"
        return (
            f"{self.unit.name} may still be in remote. Press {self.local_key} there to"
            " use its keys."
        )

    def begin_write(
        self, ctx: SequenceContext, *, turning_off: bool = False
    ) -> list[str]:
        self._odd = None
        if turning_off:
            return []
        with ctx.optional_io([]):
            errors = self.collect_errors(ctx)
            self._require_still(ctx, self._changes or list(self.unit.limits))
        return [f"In the error list before this call: {text}" for text in errors]

    @contextmanager
    def _changing(self, ctx: SequenceContext, outputs: Sequence[str]) -> Iterator[list]:
        """A write sequence that changes only these outputs, and gives way to a turn-off
        before each command. Yields the errors from before it."""
        self._changes = outputs
        try:
            with self.write_sequence(ctx) as found, ctx.optional_io([]):
                yield found
        finally:
            self._changes = ()

    @contextmanager
    def _reading(self, ctx: SequenceContext, what: str) -> Iterator[None]:
        """A sequence that only reads. It gives way to a turn-off before each query, and
        then gives the panel back."""
        self._odd = None
        try:
            with ctx.optional_io([]):
                yield
        except TurnOffFirst:
            ctx.skip_error_collection()
            raise self._gave_way(what) from None
        self._give_back(ctx)

    def _require_still(self, ctx: SequenceContext, outputs: Sequence[str]) -> None:
        """Before a write to ``outputs``, everything that can change an output by itself
        must be off: with tracking, a setting for one output also goes to another."""
        unit = self.unit.name
        found = self.movers(ctx, outputs)
        if self._odd is None:
            self._unanswered = False
        if moving := _lines(found, MOVES):
            way = f"Try again. If it stays, {unit}_status with full shows what {unit} answered."
            if "on" in found.values():
                first = f"Press {self.local_key} first if it's in remote, then turn"
                way = f"{first if self.local_key else 'Turn'} that off at the panel."
            raise ToolError(
                f"Nothing was changed, as an output could move. {'. '.join(moving)}.",
                unit=unit,
                next_step=way,
            )
        for output in outputs:
            self._heed(ctx, output)

    def _heed(
        self, ctx: SequenceContext, output: str, volts: float | None = None
    ) -> None:
        """Refuse what the family does (``refuses``)."""
        if found := self.refuses(ctx, output, volts):
            why, way = found
            what = f"Nothing was changed. {why}"
            raise ToolError(what, unit=self.unit.name, next_step=way)

    def end_write(self, ctx: SequenceContext) -> None:
        """Read the errors, but before a turn-off that waits, or after a turn-off, ask
        nothing: a stop ends with its outputs. On a bus that others use, either step can be
        refused, which mustn't hide what the call did."""
        try:
            if ctx.authority.route != "safe":
                with suppress(TurnOffFirst), ctx.optional_io([]):
                    for text in [*self.collect_errors(ctx), *self._doubt()]:
                        ctx.note(text)
            self._give_back(ctx)
        except NotSent as error:
            if self.unit.address is None:
                raise
            ctx.note(f"Beamfind couldn't finish with {self.unit.name}: {error}")

    def collect_errors(self, ctx: SequenceContext) -> list[str]:
        """The rest stays for the next call if a turn-off waits."""
        found = []
        while len(found) < ERRORS_MAX and not ctx.turn_off_waiting:
            if (error := self.read_error(ctx)) is None:
                break
            found.append(error)
        return found

    # What the outputs read

    def misread(self, command: str, reply: str) -> None:
        self._odd = self._odd or f"{self.unit.name} answered {command} with {reply!r}"

    def _doubt(self) -> list[str]:
        """What to say of values that stand, though a reply had the wrong form."""
        text = f"{self._odd}. Any value here may belong to another question."
        return [] if self._odd is None else [text]

    def _record(
        self,
        ctx: SequenceContext,
        readings: Mapping[str, OutputState],
        voltages: Mapping[str, str] | None = None,
    ) -> None:
        """Store fresh readings, and what to say of the voltage on those that are off."""
        timed = output_readings.store(
            ctx.unit, self.unit.limits, readings, self.timer, time.time(), whole=True
        )
        # A new connection forgets what turned an output on. Its timer doesn't.
        ctx.unit.turned_on_by = {**ctx.unit.turned_on_by, **timed}
        if voltages:
            ctx.unit.snapshot = {**ctx.unit.snapshot, "voltage_lines": dict(voltages)}

    def _unsure(self, readings: Mapping[str, OutputState]) -> list[str]:
        """What the family knows of why these came out unknown."""
        unknown = (output for output, live in readings.items() if live == "unknown")
        return [" ".join(why) for why in map(self.why_unknown, unknown) if why]

    def _or_why(self, output: str, live: OutputState, step: str) -> tuple[str, str]:
        """This way out, or the family's reason and its way, where OFF might not help."""
        why = self.why_unknown(output) if live == "unknown" else None
        return (f" {why[0]}", why[1]) if why else ("", step)

    def _withdraw(self, ctx: SequenceContext) -> None:
        """Take back what they read, by name, or an off would count if the link goes."""
        self._record(ctx, dict.fromkeys(self.unit.limits, "unknown"))

    def _alike(self, output: str) -> list[str]:
        """The outputs that share this one's switch, and itself."""
        return [*self.unit.limits] if self.one_switch else [output]

    def _read_one(self, ctx: SequenceContext, output: str) -> OutputState:
        """An output that reads on counts from here, even if the link goes next."""
        live = self.read_output(ctx, output)
        ctx.unit.read_outputs(dict.fromkeys(self._alike(output), live))
        return live

    def _each(
        self, ctx: SequenceContext, outputs: Sequence[str]
    ) -> Iterator[tuple[str, OutputState]]:
        """Each of these with its state, read right before it's given. One switch is asked
        once, at the first, or a key pressed in between would give two answers for it."""
        live = None
        for output in outputs:
            if live is None or not self.one_switch:
                live = self._read_one(ctx, output)
            yield output, live

    def _read_outputs(self, ctx: SequenceContext) -> dict[str, OutputState]:
        readings = dict(self._each(ctx, [*self.unit.limits]))
        self._record(ctx, readings)
        if self._set_up != ctx.unit.generation:
            text = self._in_remote()
            ctx.edit_notices(lambda found: found if text in found else [*found, text])
        return readings

    def snapshot(self, ctx: SequenceContext) -> dict:
        self._read_outputs(ctx)
        return ctx.unit.snapshot

    def outputs_not_off(self, ctx: SequenceContext) -> list[str]:
        return output_readings.not_off(self._read_outputs(ctx))

    def idle_read(self) -> Callable[[SequenceContext], dict | None]:
        return self._idle_snapshot

    def _idle_snapshot(self, ctx: SequenceContext) -> dict | None:
        """The outputs and nothing else. An error in the list waits for a call."""
        snapshot = None if ctx.turn_off_waiting else self.snapshot(ctx)
        self._give_back(ctx)
        return snapshot

    def busy_reasons(self, state: UnitState, *, trust_off: bool = True) -> list[str]:
        """Each output unless it is off, with the way out. Without ``trust_off``
        (``idle_read``) an off counts as unknown."""
        unit = self.unit.name
        reasons = [] if state.unreachable else super().busy_reasons(state)
        way = f"{unit}_output_off or bench_safe turns it off and reads it again"
        busy = output_readings.not_idle(state, self.unit.limits, trust_off=trust_off)
        for output, live in busy.items():
            found = f"last read {live}"
            if live == "off":
                found += ", but its key may have been pressed since"
            reasons.append(f"{unit} {output} {found}: {way}")
        if self.timer is not None:
            reasons.extend(self.timer.busy_reasons())
        return reasons

    @tool(name="status", title="Supply status", effect=Effect.PASSIVE)
    async def status(self, call: CallContext, args: StatusArgs) -> SupplyStatus:
        """Read each output's switch, its settings and what it gives.
        Null readings are unknown. The notes say if an output that's off still has
        voltage on it, or one that's on is at its current limit. This doesn't read the
        supply's own shutoffs: preview_output_on does, and says if one tripped. With
        full, also read what can change an output by itself. To raise limits, give after with every output's limits, changed where
        they should go up, and copy the change line into limits_raise."""
        return await self._submit(
            call,
            "status",
            lambda ctx: self._status(ctx, args.full, args.after),
            writes=False,
        )

    def _status(
        self, ctx: SequenceContext, full: bool, after: LimitTables | None
    ) -> SupplyStatus:
        identity = ctx.unit.identity
        assert identity is not None
        movers = setup = None
        change = None if after is None else self._proposed_change(after)
        with self._reading(ctx, "status"):
            outputs = {
                output: self._output_status(ctx, output, live)
                for output, live in self._each(ctx, [*self.unit.limits])
            }
            if full:
                movers = _lines(self.movers(ctx, list(outputs)), MOVES)
                setup = self.connected(ctx).setup
            # untested: hp66xx-trip-state
            tripped = self._found_tripped(ctx, outputs) if self.trip_reads_on else []
            errors = self.collect_errors(ctx)
            if full and self._odd is None:
                self._unanswered = False
        left = {
            output: line
            for output, found in outputs.items()
            if found.output == "off"
            and (line := self._voltage_line(output, found.volts, found.volts_set))
        }
        self._record(ctx, {o: found.output for o, found in outputs.items()}, left)
        unsure = self._unsure({o: found.output for o, found in outputs.items()})
        set_to = {o: (found.volts_set, found.amps_set) for o, found in outputs.items()}
        limited = self._limited(outputs, set_to)
        frozen = [ctx.frozen_notice] if ctx.frozen_notice else []
        return SupplyStatus(
            model=identity.row.idn_model,
            firmware=identity.firmware,
            serial=identity.serial,
            change=change,
            notices=[*ctx.unit.notices, *self.limit_notices(), *frozen],
            outputs=outputs,
            timers={o: view for o in outputs if (view := self.timer.view(o))},
            movers=movers,
            setup=setup,
            errors=errors,
            notes=[*tripped, *left.values(), *limited, *unsure, *self._doubt()],
        )

    def _found_tripped(
        self, ctx: SequenceContext, outputs: Mapping[str, OutputStatus]
    ) -> list[str]:
        """A line for each output with a trip, on a supply whose switch may not show it."""
        found = [
            trip_line(output, self._trips(ctx, output), status.output)
            for output, status in outputs.items()
        ]
        return [line for line in found if line]

    def _limited(
        self,
        found: Mapping[str, Measured | OutputStatus],
        set_to: Mapping[str, tuple[float | None, float | None]],
    ) -> list[str]:
        """A line for each output that says it's in constant current."""
        lines = []
        for output, now in found.items():
            volts, amps = set_to[output]
            volts = self.rated(output).signed(volts)
            lines.append(at_limit_line(output, now.regulation, now.volts, volts, amps))
        return [line for line in lines if line]

    def _voltage_line(
        self, output: str, volts: float | None, volts_set: float | None
    ) -> str | None:
        volts_set = self.rated(output).signed(volts_set)
        return voltage_line(output, volts, volts_set, self.off_volts)

    def _output_status(
        self, ctx: SequenceContext, output: str, live: OutputState
    ) -> OutputStatus:
        volts_set, amps_set = self.read_setpoints(ctx, output)
        measured = self.read_measured(ctx, output, live == "on")
        return OutputStatus(
            output=live, volts_set=volts_set, amps_set=amps_set, **vars(measured)
        )

    def _gave_way(self, what: str) -> ToolError:
        return output_readings.gave_way(self._went_first(), self.unit.name, what)

    def _went_first(self) -> str:
        return output_readings.went_first(self.timer, self.unit.limits)

    @tool(name="configure", title="Set a supply output", effect=Effect.CONFIGURE)
    async def configure(
        self, call: CallContext, args: ConfigureArgs
    ) -> ConfigureResult:
        """Set the volts, the amps or both of an output that's off, and read them back.
        A value between two of the supply's steps goes down to the lower one. This is
        refused while anything set at the panel, such as tracking or a timer, can change
        an output by itself, and it never turns an output on."""
        unit = self.unit.name
        wanted = args.model_dump(include={"volts", "amps"}, exclude_none=True)
        channel = {o.casefold(): o for o in self.unit.limits}.get(
            args.channel.casefold()
        )
        if channel is None or not wanted:
            raise ToolError(
                f"Give {listed(self.unit.limits, 'or')}, and volts, amps or both.",
                unit=unit,
            )
        return await self._submit(
            call, "configure", lambda ctx: self._configure(ctx, channel, wanted)
        )

    def _configure(
        self, ctx: SequenceContext, output: str, wanted: Mapping[Quantity, float]
    ) -> ConfigureResult:
        notes: list[str] = []
        targets = {q: self._target(output, q, v, notes) for q, v in wanted.items()}
        with ctx.report_writes_on_error():
            try:
                with self._changing(ctx, [output]) as found:
                    self._require_off(ctx, output)
                    ctx.check_cancelled()
                    for quantity, value in targets.items():
                        self.write_setpoint(ctx, output, quantity, float(value))
                    volts, amps = self.read_setpoints(ctx, output)
            except TurnOffFirst:
                raise self._gave_way("change") from None
        held = {"volts": volts, "amps": amps}
        for quantity, value in targets.items():
            got = held[quantity]
            # untested: hp66xx-read-back
            if got is None or Decimal(str(got)) != value:
                now = "nothing that can be read" if got is None else f"{got:g}"
                raise ToolError(
                    f"{output}'s {quantity} read back as {now} after {value} was sent.",
                    unit=self.unit.name,
                    next_step=f"Check {self.unit.name}_status before you use {output}.",
                )
        return ConfigureResult(
            channel=output, volts=volts, amps=amps, notes=[*found, *notes]
        )

    def _target(
        self, output: str, quantity: Quantity, value: float, notes: list[str]
    ) -> Decimal:
        """What to send for ``value``: down to the step, but only once it has passed the
        limit itself, so that rounding never brings one under it."""
        self._check_most(output, quantity, value)
        step, asked = getattr(self.rated(output), f"{quantity}_step"), exact(value)
        target = asked // step * step
        if target != asked:
            notes.append(
                f"{output}'s {quantity} went down from {asked} to {target}, since they go"
                f" in steps of {step}."
            )
        lowest = self.rated(output).lowest_amps
        if quantity == "amps" and target < lowest:
            raise ToolError(
                f"{shown(value)} A is too little for {output}. The least is {lowest} A.",
                unit=self.unit.name,
                next_step=f"Set at least {lowest} A.",
            )
        return target

    def _check_most(self, output: str, quantity: Quantity, value: float) -> None:
        """Refuse more than an output may be set to: its limit, or a step of the setting
        below where the bench file asks for its own shutoff."""
        (name, unit), policy = SHUTOFFS[quantity], self.policy(output)
        if problem := self._cap_problem(output, quantity, policy):
            way = f"Raise {quantity} for {output} with {self.unit.name}_limits_raise."
            raise ToolError(f"{problem}.", unit=self.unit.name, next_step=way)
        step = getattr(self.rated(output), f"{quantity}_step")
        most, why = exact(getattr(self.ceilings(output), quantity)), "its limit"
        if (cap := self._cap(output, quantity, policy)) is not None:
            most, why = exact(cap) - step, f"a step below the {name} you asked for"
        if exact(value) > most:
            raise ToolError(
                f"{shown(value)} {unit} is too much for {output}. The most is"
                f" {shown(float(most))} {unit}, {why}.",
                unit=self.unit.name,
                next_step=f"Set at most {shown(float(most))} {unit}.",
            )

    def _read_now(self, ctx: SequenceContext, output: str) -> OutputState:
        live = self._read_one(ctx, output)
        if live != live_in(ctx.unit.snapshot, output):
            # Somebody has used the panel, so what the others read is out of date too.
            self._record(ctx, dict.fromkeys(self._alike(output), live))
        return live

    def _require_off(self, ctx: SequenceContext, output: str) -> None:
        live, unit = self._read_now(ctx, output), self.unit.name
        if live != "off":
            change = (
                f"Change it with {unit}_set_live, or turn" if live == "on" else "Turn"
            )
            way = f"{change} it off with {unit}_output_off first."
            why, way = self._or_why(output, live, way)
            raise ToolError(
                f"Nothing was changed: {output} reads {live}, and only an output that"
                f" reads off can be set.{why}",
                unit=unit,
                next_step=way,
            )

    # Turning on

    def _named(self, names: Sequence[str]) -> list[str]:
        """These outputs, in this order, by the names they have here."""
        known = {output.casefold(): output for output in self.unit.limits}
        found = [known.get(name.casefold()) for name in names]
        if None in found or len(set(found)) != len(found):
            raise ToolError(
                f"Name one or more of {listed(self.unit.limits)}, each once.",
                unit=self.unit.name,
            )
        return found

    def _going_on(self, names: Sequence[str]) -> list[str]:
        """The outputs of a turn-on. One switch turns on every output, so all are named."""
        found = self._named(names)
        others = [o for o in self.unit.limits if o not in found]
        if self.one_switch and others:
            raise ToolError(
                f"{self.unit.name} has one switch for all its outputs, so"
                f" {listed(others)} would come on too.",
                unit=self.unit.name,
                next_step=f"Name {listed(self.unit.limits)}. Set those you don't need to"
                " 0 V first.",
            )
        return found

    def _timer_problem(self) -> str | None:
        """Why no output may be turned on or changed live: nothing would turn it off at
        its deadline, or an earlier stop could still turn it off."""
        unit = self.unit.name
        if self.timer is not None and not self.timer.is_stopped():
            if not (left := self.timer.stopping()):
                return None
            return (
                f"A stop of {listed(left)} hasn't been read off yet, and Beamfind goes on with it, so"
                f" no output of {unit} can be turned on or changed live. bench_status says"
                " when that's over."
            )
        return (
            f"{unit}'s service timer has stopped, so no output can be turned on or changed"
            f" live until the service restarts. Turn off what's on with {unit}_output_off"
            " or bench_safe, then use bench_restart."
        )

    def _read_ready(
        self, ctx: SequenceContext, output: str, policy: ChannelPolicy | None = None
    ) -> Ready:
        """What an output holds, under ``policy`` or the limits in force. Refused if anything of it couldn't be read, or if any
        answer so far was odd, since the link may then be a reply behind."""
        volts, amps = self.read_setpoints(ctx, output)
        trips = self._trips(ctx, output)
        self._refuse_unread(output, volts, amps, *self._as_read(trips))
        policy = policy or self.policy(output)
        caps = {quantity: self._cap(output, quantity, policy) for quantity in trips}
        return Ready(output, volts, amps, trips, caps)

    def _trips(self, ctx: SequenceContext, output: str) -> dict[Quantity, Trip]:
        """An output's shutoffs. One that the family left out by mistake is unread."""
        trips = self.read_trips(ctx, output)
        for quantity, (name, _) in SHUTOFFS.items():
            if quantity not in (*trips, *self.unreadable.which):
                self._odd = self._odd or f"{output}'s {name} wasn't read"
        return trips

    def _as_read(self, trips: Mapping[Quantity, Trip]) -> list[object]:
        """What was read of these shutoffs, without the level where there's none."""
        without = self.no_level.which
        return [*chain(*(t[1:] if q in without else t for q, t in trips.items()))]

    def _refuse_unread(self, output: str, *values: object) -> None:
        if self._odd is not None or None in values or "unknown" in values:
            why = self._odd or f"{output} couldn't all be read"
            raise ToolError(
                f"{why}, so what {output} holds isn't known.",
                unit=self.unit.name,
                next_step="Try again.",
            )

    def _ready(self, ctx: SequenceContext, output: str) -> Ready:
        """An output as a turn-on needs it: off, and set to what may go on."""
        if above := self._above_rating(output):
            raise ToolError(above[0], unit=self.unit.name, next_step=above[1])
        live, unit = self._read_now(ctx, output), self.unit.name
        # untested: hp66xx-trip-state
        if live == "on" and self.trip_reads_on:
            trips = self._trips(ctx, output)
            self._refuse_unread(output, *self._as_read(trips))
            self._refuse_tripped(output, trips, live)
        if live != "off":
            way = f"{unit}_set_live changes an output that's on."
            off = f"Use {unit}_output_off first."
            why, way = self._or_why(output, live, way if live == "on" else off)
            what = f"{output} reads {live}, and only an output that reads off is turned on."
            raise ToolError(f"{what}{why}", unit=unit, next_step=way)
        one = self._read_ready(ctx, output)
        if self.no_clear is not None:
            self._refuse_tripped(output, one.trips, live)
        self._check_settings(one)
        self._heed(ctx, output, one.volts)
        return one

    def _refuse_tripped(
        self, output: str, trips: Mapping[Quantity, Trip], live: OutputState
    ) -> None:
        """Refuse a trip that no turn-on clears, or none while the output reads on."""
        if line := trip_line(output, trips, live):
            unit = self.unit.name
            way = self.no_clear or f"Use {unit}_output_off first."
            raise ToolError(line, unit=unit, next_step=way.format(output=output))

    def _check_settings(self, one: Ready) -> None:
        """Refuse what an output may not go on at, or be changed to while it's on."""
        self._check_most(one.output, "volts", one.volts)
        self._check_most(one.output, "amps", one.amps)
        one.check_panel(self.rated(one.output).volts_step, self.words.raise_volts)

    def _approval(
        self, ctx: SequenceContext, found: Sequence[Ready], timer_s: float | str
    ) -> dict[str, Any]:
        """The arguments of a turn-on that the server words: what these outputs hold,
        and the text that the person approves."""
        lines = {one.output: self.policy(one.output)["high_voltage_v"] for one in found}
        port = [self.own_port] if self.own_port and self.on_own_port else []
        port += filter(None, (self.off_caveat, self.caution()))
        words = self.words
        if self.on_own_port:
            # untested: dp800-answer-time
            later = words.comes_on.replace("15 seconds", f"{OWN_PORT_S:g} seconds")
            words = words._replace(comes_on=later)
        return {
            "expect": {o.output: Expect(volts=o.volts, amps=o.amps) for o in found},
            "high_voltage": high_voltage_text(
                (one.output, one.volts, line)
                for one in found
                if (line := lines[one.output]) != NONE and crosses(one.volts, line)
            ),
            "notes": turn_on_notes(
                found,
                timer_s,
                self.rated,
                words,
                self.no_level.why,
                [*port, *self._standing_lines()],
                untested=ctx.unit.identity.unconfirmed,
                can_fail=self.can_fail,
                one_switch=self.one_switch,
            ),
        }

    def _preview_on(
        self, ctx: SequenceContext, channels: list[str], timer_s: float | str
    ) -> PreviewOnResult:
        """Read what a turn-on would, and stop where it would."""
        found: list[Ready] = []
        with self._reading(ctx, "preview"):
            try:
                if (blocked := self._timer_problem()) is None:
                    self._require_still(ctx, channels)
                    found = [self._ready(ctx, output) for output in channels]
            except ToolError as error:
                blocked = f"{error.what} {error.next_step}"
        arguments = None
        if found:
            given = self._approval(ctx, found, timer_s)
            arguments = OutputOnArgs(channels=channels, timer_s=timer_s, **given)
        return PreviewOnResult(arguments=arguments, blocked=blocked)

    @tool(
        name="preview_output_on",
        title="Preview turning on supply outputs",
        effect=Effect.PASSIVE,
    )
    async def preview_output_on(
        self, call: CallContext, args: PreviewOnArgs
    ) -> PreviewOnResult:
        """Preview turning on one or more of the supply's outputs, and change nothing.
        Copy arguments exactly to output_on. If there are none, blocked gives the first
        reason."""
        channels, timer_s = self._going_on(args.channels), args.timer_s
        if timer_s is None:
            given = self.unit.timer_default_s
            timer_s = max(MIN_TIMER_S, float(given)) if given else "none"
        return await self._submit(
            call,
            "preview_output_on",
            lambda ctx: self._preview_on(ctx, channels, timer_s),
            writes=False,
        )

    @contextmanager
    def _energizing(self, ctx: SequenceContext) -> Iterator[None]:
        """Let the family send an ON or change a shutoff. The worker itself doesn't
        refuse those to a call that never committed, so this does."""
        if ctx.op_id is None:
            raise Refused("An output is turned on only after the call's commit.")
        self.energizing = True
        try:
            yield
        finally:
            self.energizing = False

    def _check_approval(
        self, ctx: SequenceContext, args: OutputOnArgs, found: Sequence[Ready]
    ) -> None:
        """Refuse a call whose text isn't what the supply holds now."""
        now = self._approval(ctx, found, args.timer_s)
        lines = json.dumps(now["notes"], ensure_ascii=False)
        problem = high_voltage_refusal(
            now["high_voltage"], args.high_voltage, armed=False
        ) or checked_text_problem(
            args.notes,
            now["notes"],
            mismatch=f"notes must be these lines, word for word: {lines}",
        )
        if args.expect != now["expect"]:
            held = [f"{one.output} {at(one.volts, one.amps)}" for one in found]
            problem = f"The supply has {listed(held)}, not what expect says."
        if problem:
            raise ToolError(
                f"Nothing was turned on. {problem}",
                unit=self.unit.name,
                next_step=f"Preview it again with {self.unit.name}_preview_output_on.",
            )

    def _output_on(
        self, ctx: SequenceContext, args: OutputOnArgs, outputs: list[str]
    ) -> OutputOnResult | FailedRaise:
        """Read all that the approval depends on, commit, start the timer and switch on.
        Everything gives way to a turn-off, the readings after the ON too."""
        with self._approving(ctx, outputs, "turn-on") as change:
            found = [self._ready(ctx, output) for output in outputs]
            self._check_approval(ctx, args, found)
            detail = {
                **args.model_dump(exclude={"notes"}),
                "shutoffs": {one.output: one.after for one in found},
                "serial": self.unit.known_as,
            }
            values = {
                one.output: ChannelLimit(volts=one.volts, amps=one.amps)
                for one in found
            }
            change.commit(self.timer.plan(outputs, args.timer_s), detail, values)
            self._withdraw(ctx)
            return self._switch_on(ctx, change, found)

    @contextmanager
    def _approving(
        self, ctx: SequenceContext, outputs: Sequence[str], what: str
    ) -> Iterator[ApprovedChange]:
        """The frame of a call that the user approved for these outputs."""
        change = ApprovedChange(ctx, self.timer)
        try:
            if problem := self._timer_problem():
                ctx.skip_error_collection()
                raise TimerStopped
            with change, self._changing(ctx, outputs) as errors:
                for text in errors:
                    ctx.note(text)
                yield change
        except TurnOffFirst:
            raise self._gave_way(what) from None
        except TimerStopped:
            why = problem or self._timer_problem()
            raise ToolError(why, unit=self.unit.name) from None
        except TransportError as error:
            if change.op_id is not None:
                way = f"{self.unit.name}_output_off"
                error.add_note(f"{listed(outputs)} may be on. Use {way}.")
            raise

    def _set_shutoffs(self, ctx: SequenceContext, one: Ready, cleared: list) -> None:
        """Set what has to change, and only then clear what has tripped: the cause should
        be gone first (DP800 PG p. 2-55). The last look reads both back."""
        output = one.output
        with self._energizing(ctx):
            for quantity, trip in one.after.items():
                if trip[:2] != one.trips[quantity][:2]:
                    self.write_trip(ctx, output, quantity, trip.level)
            with ctx.optional_io(cleared):
                for quantity, trip in one.trips.items():
                    if trip.tripped:
                        self.clear_trip(ctx, output, quantity)

    def _switch_on(
        self, ctx: SequenceContext, change: ApprovedChange, found: Sequence[Ready]
    ) -> OutputOnResult | FailedRaise:
        """After the commit: the shutoffs, one look at everything that was approved, then
        the ONs with nothing asked in between.

        ``failed`` drops the timers, so it's only for a call that sent neither an ON nor
        a clear: that a clear leaves the output off is one sentence in a manual."""
        outputs, unit = [one.output for one in found], self.unit.name
        cleared, sent, stopped = [], [], ""
        approved = [replace(one, trips=one.after) for one in found]
        try:
            for one in found:
                self._set_shutoffs(ctx, one, cleared)
            states = self._each(ctx, outputs)
            for one in approved:
                live = next(states)[1]
                now = self._read_ready(ctx, one.output).unlike(one)
                if live != "off" or now:  # what reads on is said below
                    also = f" It {listed(now)}." if now else ""
                    raise ToolError(f"{one.output} isn't as you approved it.{also}")
            for each in [outputs] if self.one_switch else [[o] for o in outputs]:
                if stopped := change.stop_line(*TIMER_GONE, own_s=OWN_PORT_S):
                    break
                self._withdraw(ctx)  # or an off would count if the link goes now
                with self._energizing(ctx), ctx.optional_io(sent):
                    self.send_on(ctx, each)
        except NOT_SENT as error:
            stopped = self._why(error)
        if sent:
            on = len(outputs) if self.one_switch else len(sent)
            return self._read_after(ctx, change, approved, on, stopped)
        what = f"Beamfind sent no ON. {stopped}"
        if any(one.after != one.trips for one in found):
            what += " The supply's own shutoffs may be set by now."
        readings = {}
        with suppress(TurnOffFirst, NotSent):  # the bus may still be in use
            # Unknown since the commit, and bench_status would go on saying so.
            readings = {} if self._odd else self._read_outputs(ctx)
        seen = {"reason": stopped, "outputs": readings}
        # untested: dp800-clear-only
        change.outcome("unknown" if cleared else "failed", seen)
        for output in outputs:
            live = readings.get(output)
            if live == "on" or (cleared and live != "off"):
                how = "reads" if live == "on" else "may be"
                what += f" {output} {how} on. Use {unit}_output_off."
        way = self._timer_problem() or f"{unit}_preview_output_on proposes a new call."
        return FailedRaise(ToolError(what, unit=unit, next_step=way))

    def _why(self, error: Exception) -> str:
        """Why a command wasn't sent, from one of the ``NOT_SENT`` errors."""
        if isinstance(error, TurnOffFirst):
            return f"{self._went_first()}."
        return error.what if isinstance(error, ToolError) else f"{error}."

    def _read_after(
        self,
        ctx: SequenceContext,
        change: ApprovedChange,
        found: Sequence[Ready],
        sent: int = 0,
        stopped: str = "",
    ) -> OutputOnResult | FailedRaise:
        """What an approved call did to these outputs, as it should have left them. It's
        done only if each reads on and like that, and no shutoff says that it tripped: no
        guide says what the switch reads after a trip. ``stopped`` is why only the first
        ``sent`` were sent an ON, and with none ``sent`` they were on before."""
        unit, measured, set_to, tripped = self.unit.name, {}, {}, {}
        wrong = []
        outputs = [one.output for one in found]
        # The journal gets what is read from here on, however far that comes.
        seen = {"outputs": {}, "tripped": tripped} | (
            {"reason": stopped} if stopped else {}
        )
        change.outcome("unknown", seen)
        try:
            readings = seen["outputs"] = self._read_outputs(ctx)
            for one in found:
                output, on = one.output, readings[one.output] == "on"
                volts, amps = set_to[output] = self.read_setpoints(ctx, output)
                measured[output] = self.read_measured(ctx, output, on)
                trips = self._trips(ctx, output).items()
                tripped[output] = [SHUTOFFS[q][0] for q, t in trips if t.tripped]
                # What wasn't read is odd already, and a trip has a line of its own.
                if None in (volts, amps):
                    volts, amps = one.volts, one.amps
                unread = {None, "unknown"}
                read = {
                    q: t
                    for q, t in trips
                    if not (t.tripped or unread & {*self._as_read({q: t})})
                }
                held = replace(one, volts=volts, amps=amps, trips=read)
                if now := held.unlike(one):
                    wrong.append(
                        f"{output} isn't as you approved it. It {listed(now)}."
                        f" {unit}_output_off turns it off."
                    )
        except (TurnOffFirst, NotSent) as error:
            went = outputs[:sent] if stopped else outputs
            why = self._why(error).rstrip(".")
            seen["reason"] = f"{why}, so it wasn't checked to the end."
            what = f"{listed(went)} may be on. {seen['reason']}"
            if stopped and len(went) < len(outputs):
                what += f" No ON was sent for {listed(outputs[len(went) :])}: {stopped}"
            way = f"Once it has finished, call {unit}_status."
            return FailedRaise(ToolError(what, unit=unit, next_step=way))
        on = [output for output in outputs if readings[output] == "on"]
        # untested: dp800-trip-state
        doubt = wrong or stopped or self._odd or any(tripped.values())
        # Done would also drop an earlier timer whose turn-off is waiting by now.
        if on == outputs and not (doubt or ctx.turn_off_waiting):
            change.outcome("done", seen)
        owners = dict.fromkeys(on, change.op_id)
        ctx.unit.turned_on_by = {**ctx.unit.turned_on_by, **owners}
        wall = change.plan.deadline_wall
        notes = turned_on_notes(
            {output: readings[output] for output in outputs},
            tripped,
            stopped,
            f"{unit}_output_off",
            self.words.stays_off,
            timed=wall is not None,
            was_on=not sent,
        )
        return OutputOnResult(
            op_id=change.op_id,
            outputs=readings,
            set_to=set_to,
            measured=measured,
            timer_s=change.plan.timer_s,
            deadline=None if wall is None else _clock_text(wall),
            notes=[
                *notes,
                *wrong,
                *self._limited(measured, set_to),
                *self._unsure(readings),
            ],
        )

    async def _submit(
        self,
        call: CallContext,
        name: str,
        sequence: Callable[[SequenceContext], Any],
        **how: Any,
    ) -> Any:
        """Run a tool's sequence, a writing one unless ``how`` says, and raise the
        failure if it returned one. One that raises gives the panel back as well."""
        unit = self.unit.name

        def framed(ctx: SequenceContext) -> Any:
            try:
                return sequence(ctx)
            except BaseException as error:
                ctx.skip_error_collection()  # the worker's query would take the panel
                link = ctx.transport
                if ctx.unit.remote != "local" and link and not link.poisoned:
                    try:
                        with ctx.cleanup(), ctx.framing():
                            self._give_back(ctx)
                    except Exception as failure:  # noqa: BLE001 - a note on the error
                        error.add_note(f"{self._in_remote()} {failure}")
                raise

        result = await call.app.workers[unit].submit(
            framed,
            label=f"{unit}_{name}",
            authority=call.authority,
            deadline_s=READ_S,
            **{"writes": True, **how},
        )
        return settled(result)

    @tool(
        name="output_on",
        title="Turn on supply outputs",
        effect=Effect.ENERGIZE,
        armable=False,
    )
    async def output_on(self, call: CallContext, args: OutputOnArgs) -> OutputOnResult:
        """Turn on one or more of the supply's outputs, in the order given.
        The user approves each call. Copy every argument from preview_output_on. Each
        output must read off and hold what expect says. This first sets the supply's own
        shutoffs where the bench file asks for them, but never loosens one, and clears
        one that tripped if the notes say so. Beamfind starts any timer before that and
        tries to turn the outputs off at the deadline, or when the service stops. Check
        the notes: they say first if only some of them came on."""
        outputs = self._going_on(args.channels)
        return await self._submit(
            call, "output_on", lambda ctx: self._output_on(ctx, args, outputs)
        )

    # Changing an output that's on

    def _read_live(self, ctx: SequenceContext, output: str, expect: Expect) -> Ready:
        """An output as a live change needs it: on, set as approved, with no trip."""
        live = self._read_now(ctx, output)
        found = f"reads {live}"
        if live == "on":
            one = self._read_ready(ctx, output)
            tripped = any(trip.tripped for trip in one.trips.values())
            if (one.volts, one.amps) == (expect.volts, expect.amps) and not tripped:
                return one
            found = f"is on {at(one.volts, one.amps)}"
            found += ", though a shutoff of its own tripped" if tripped else ""
        raise ToolError(
            f"Nothing was changed, since {output} {found}. It has to be on, at what"
            " expect_before says.",
            unit=self.unit.name,
            next_step=f"{self.unit.name}_status reads it again.",
        )

    def _set_live(
        self,
        ctx: SequenceContext,
        args: SetLiveArgs,
        output: str,
        wanted: Mapping[Quantity, float],
    ) -> OutputOnResult | FailedRaise:
        """Read, commit and start the new timer. Then write, what goes down first, so that
        no pair in between is above the one before or the one approved. Never an ON."""
        unit, notes, sent, stopped = self.unit.name, [], [], ""
        with self._approving(ctx, [output], "change") as change:
            before = self._read_live(ctx, output, args.expect_before)
            targets = {q: self._target(output, q, v, notes) for q, v in wanted.items()}
            after = replace(before, **{q: float(v) for q, v in targets.items()})
            self._check_settings(after)
            self._heed(ctx, output, after.volts)
            line = self._approval(ctx, [after], "none")["high_voltage"]
            if problem := high_voltage_refusal(line, args.high_voltage, armed=False):
                said = f"{problem[:1].upper()}{problem[1:]}"
                raise ToolError(f"Nothing was changed. {said}", unit=unit)
            detail = {**args.model_dump(), "serial": self.unit.known_as}
            values = {output: ChannelLimit(volts=after.volts, amps=after.amps)}
            change.commit(self.timer.plan([output], args.timer_s), detail, values)
            try:
                for quantity in sorted(
                    targets, key=lambda q: getattr(after, q) > getattr(before, q)
                ):
                    if stopped := change.stop_line(*TIMER_GONE, own_s=OWN_PORT_S):
                        break
                    value = getattr(after, quantity)
                    with ctx.optional_io(sent):
                        self.write_setpoint(ctx, output, quantity, value)
            except NOT_SENT as error:
                stopped = self._why(error)
            if not sent:
                change.outcome("failed", {"reason": stopped})
            if stopped:
                what = f"{output} may have changed" if sent else "Nothing was changed"
                way = self._timer_problem() or f"Check {unit}_status."
                error = ToolError(f"{what}. {stopped}", unit=unit, next_step=way)
                return FailedRaise(error)
            result = self._read_after(ctx, change, [after])
            result.notes.extend([*notes, *self._sooner(output, change.plan.deadline)])
            return result

    def _sooner(self, output: str, own: float | None) -> list[str]:
        """After a live change: whose timer turns this output off before the new deadline of
        its ``own`` does, or None for never. Its old timer still stands here."""
        others = [o for o in self._alike(output) if o != output]
        timers = filter(None, map(self.timer.earliest, others))
        first = min(timers, key=lambda timer: timer.deadline, default=None)
        if first is None or (own is not None and own <= first.deadline):
            return []
        when = _clock_text(first.deadline_wall)
        return [
            f"{first.channel}'s timer ends first, at {when}, and turns all outputs off."
        ]

    @tool(
        name="set_live",
        title="Change a live supply output",
        effect=Effect.ENERGIZE,
        armable=False,
    )
    async def set_live(self, call: CallContext, args: SetLiveArgs) -> OutputOnResult:
        """Change the volts, the amps or both of a supply output that's on, and set or
        remove its timer if the user asks for that.
        The user approves each call. Give only what changes, last, and what the output
        is set to now as expect_before. With timer_s Beamfind tries to turn the output off
        within that time of the change, whatever its timer was before. Without it that
        timer goes on. A value between two of the
        supply's steps goes down to the lower one. This never turns an output on, and
        never changes the supply's own shutoffs."""
        [output] = self._named([args.channel])
        wanted = args.model_dump(include={"volts", "amps"}, exclude_none=True)
        if not wanted:
            raise ToolError("Give volts, amps or both.", unit=self.unit.name)
        return await self._submit(
            call, "set_live", lambda ctx: self._set_live(ctx, args, output, wanted)
        )

    # Limits changes

    def _proposed_change(self, after: LimitTables) -> str:
        before = {output: self.policy(output) for output in self.unit.limits}
        self._refuse_no_level(after)
        proposed = complete_policies(self, after, LIMITS_WORDS)
        try:
            kind = classify(self.limits_model, before, proposed)
        except LimitsError as e:
            raise ToolError(str(e)) from e
        problems = [self.check_policy(o, policy) for o, policy in proposed.items()]
        if kind != "raise" or any(problems):
            why = " ".join(filter(None, problems)) or "They leave nothing to raise"
            raise ToolError(f"Not the limits of a raise. {why}.")
        return change_line(self.unit.name, before, proposed)

    def _refuse_no_level(self, after: LimitTables) -> None:
        """Say why before anything else that may be wrong with this change."""
        for output, table in after.items():
            if problem := self._no_level_problem(output, table):
                raise ToolError(f"{problem}.", unit=self.unit.name)

    def _check_lower(self, ctx: SequenceContext, after: Policies) -> None:
        """Off, the next turn-on sets its shutoffs. Not off, an output has to fit already,
        and so do those the bench file asks for, since a lower sets nothing."""
        for output, policy in after.items():
            live = self._read_now(ctx, output)
            if live == "off":
                continue
            problem = f"{output} reads {live}."
            if live == "on":
                one = self._read_ready(ctx, output, policy)
                limit, trips = self.resolve(output, policy), one.trips.items()
                fits = one.volts <= limit.volts and one.amps <= limit.amps
                if fits and all(t[:2] == one.after[q][:2] for q, t in trips):
                    continue
                own = listed([reads(q, t) for q, t in trips])
                own = f", with its {own}" if own else ""
                problem = f"{output} is on {at(one.volts, one.amps)}{own}."
            raise ToolError(
                f"The limits are unchanged. {problem}",
                unit=self.unit.name,
                next_step=f"Turn {output} off first with {self.unit.name}_output_off.",
            )

    def _lower(
        self, ctx: SequenceContext, call: CallContext, args: LowerArgs
    ) -> SupplyLimitsResult:
        def read() -> tuple[Policies, Policies, str]:
            self._refuse_no_level(args.limits)
            before, after = lower_policies(self, args.limits, LIMITS_WORDS)
            with self._reading(ctx, "limits change"):
                self._check_lower(ctx, after)
            return before, after, change_line(self.unit.name, before, after)

        return lower_limits(ctx, call, read, result=SupplyLimitsResult)

    @tool(
        name="limits_lower", title="Lower the supply's limits", effect=Effect.CONFIGURE
    )
    async def limits_lower(
        self, call: CallContext, args: LowerArgs
    ) -> SupplyLimitsResult:
        """Lower the bench limits for the supply and end grants covering it.
        This updates the bench file, and Beamfind uses the new limits at once. For each
        output give only what to lower. A number can replace "none", and a cap can be
        asked for. An output that's on must fit the new limits, and so must its own
        shutoffs where the bench file asks for them."""
        return await self._submit(
            call,
            "limits_lower",
            lambda ctx: self._lower(ctx, call, args),
            outlives_stops=True,
        )

    def _raise(
        self, ctx: SequenceContext, call: CallContext, args: RaiseArgs
    ) -> SupplyLimitsResult | FailedRaise:
        unit, identity = self.unit.name, ctx.unit.identity
        self._refuse_no_level(args.after)

        def check(before: Policies, after: Policies) -> CheckedRaise:
            change = change_line(unit, before, after)
            if args.change != change:
                raise ToolError(
                    f"Copy the change line exactly from {unit}_status. Expected {change}"
                )

            def recheck() -> str | None:
                with self._reading(ctx, "limits change"):
                    same = self.identify(ctx) == identity
                if same and before == {o: self.policy(o) for o in before}:
                    return None
                return (
                    "The supply or its limits changed while Beamfind was checking. Read"
                    f" {unit}_status with the proposed limits again."
                )

            return CheckedRaise(change, recheck)

        tables = args.before, args.after
        result = raise_limits(
            self, ctx, call, tables, LIMITS_WORDS, check, result=SupplyLimitsResult
        )
        if isinstance(result, FailedRaise):
            return result
        both = result.before, result.after
        raised = [t[o] for o in both[0] if both[0][o] != both[1][o] for t in both]
        if any(t["supply_volts_cap"] or t["supply_amps_cap"] for t in raised):
            ctx.note(
                "A shutoff that's already on at the supply stays as it is. To raise one"
                f" there: {self.words.raise_any}."
            )
        return result

    @tool(
        name="limits_raise",
        title="Raise the supply's limits",
        effect=Effect.ENERGIZE,
        armable=False,
    )
    async def limits_raise(
        self, call: CallContext, args: RaiseArgs
    ) -> SupplyLimitsResult:
        """Raise the bench limits for the supply. Its own shutoffs stay as they are.
        Each raise needs prompt approval. It updates the bench file, and Beamfind uses
        the new limits at once. Give every output's limits in before and after, as
        bench_status shows them. Copy change exactly from status with the proposed
        after. Lower limits separately."""
        return await self._submit(
            call, "limits_raise", lambda ctx: self._raise(ctx, call, args)
        )

    # The service timer

    def service_timer(self) -> TimerHooks:
        """A stop of the service ends a timer early: nothing would turn the output off
        after that."""
        return TimerHooks(
            new_book=self._new_timer,
            turn_off=self._timer_off,
            clean_stop=self._clean_stop,
        )

    def _new_timer(
        self, unit: str, state_dir: Path, *, state: UnitState, **given: Any
    ) -> TimerBook:
        """The supply's timer book, kept as ``timer``. ``given`` is what the App gives
        every book alike."""
        self.timer = TimerBook(
            unit,
            self.unit.known_as,
            self.unit.limits,
            state_dir,
            instrument=self.instrument_label,
            off_tool=f"{unit}_output_off",
            on_update=lambda: output_readings.refresh_timers(state, self.timer),
            **given,
        )
        self.timer.one_switch = self.one_switch
        return self.timer

    def _timer_off(
        self,
        ctx: SequenceContext,
        channel: str,
        *,
        emergency: bool,
        sending: Callable[[], AbstractContextManager[None]],
    ) -> OutputState:
        """The timer's own turn-off (``ChannelTurnOff``). After a lost reply it does the
        same as ever, whatever ``emergency`` says: before it runs, the worker has opened
        the link again and asked who is there. With one switch it ends the timers of the
        others too."""
        return self._turn_off(ctx, [channel], sending).outputs[channel]

    def _clean_stop(self, ctx: SequenceContext) -> bool:
        """Turn off what has a timer pending, and with none ask nothing. An output on
        without one was left on by choice, or turned on at the panel."""
        going = self.timer.stopping()  # a stop's own channels, asked for by somebody
        timed = [
            o
            for o in self.unit.limits
            if o in going or self.timer.pending_op(o) is not None
        ]
        if timed:
            outputs = self._turn_off(ctx, timed).outputs
            for output in going:
                if outputs[output] == "off":
                    self.timer.stop_over(output)
        else:
            ctx.skip_error_collection()
        return bool(timed)

    # Turning off. Nothing refuses it.

    def _turn_off(
        self,
        ctx: SequenceContext,
        named: list[str],
        sending: Callable[[], AbstractContextManager[None]] | None = None,
    ) -> SafeReport:
        """Every turn-off, bench_safe's too. The OFFs go out before anything is asked,
        and the last reading of the outputs, after everything else, is the verdict. A
        timer pending as an output's last OFF went out ends if that reads it off, and only
        then does the disk hear of it: a stop that starts again must not wait for that.

        ``sending`` marks each OFF of the timer's own stop, whose item ends the timer
        itself. That stop asks no more than it must, since another output's may wait."""
        everything, own = list(self.unit.limits), named if sending else []
        named = stopped = everything if self.one_switch else named
        notes: list[str] = []
        marks: dict[str, OffMark] = {}

        def send_off(outputs: list[str]) -> dict[str, OutputState]:
            self._withdraw(ctx)
            if self.timer is not None and (sending is None or self.one_switch):
                others = [output for output in outputs if output not in own]
                marks.update({o: self.timer.before_off(o) for o in others})
            with sending() if sending is not None else nullcontext():
                self.send_off(ctx, outputs)
            return self._read_outputs(ctx)

        with self.write_sequence(ctx, turning_off=True):
            readings = send_off(named)
            if left := [output for output in named if readings[output] != "off"]:
                # One output can hold another on.
                others = [output for output in everything if output not in named]
                notes.append(
                    f"{listed(left)} didn't read off after the first OFF, so every"
                    f" output got another{f', {listed(others)} too' if others else ''}."
                )
                readings, stopped = send_off(everything), everything
            stopped = [output for output in stopped if readings[output] == "off"]
            voltages = {} if sending else self._look_further(ctx, readings, notes)
            if back := [output for output in stopped if readings[output] == "on"]:
                notes.append(
                    f"{listed(back)} came on again after its OFF. All got one more."
                )
                readings = send_off(everything)
                voltages |= {output: voltage_unread(output) for output in back}
            voltages = {o: s for o, s in voltages.items() if readings[o] == "off"}
        if self._odd is not None:
            # The link may be a reply behind. The worker opens it again for one more try.
            readings, voltages = dict.fromkeys(everything, "unknown"), {}
            notes = [f"{self._odd}, so none of its answers counts."]
            with suppress(AmbiguousIO):
                ctx.poison(self._odd)
        elif all(live == "off" for live in readings.values()):
            ctx.unit.off_verified = True
        else:
            for text in self._unsure(readings):
                ctx.note(text)
        self._record(ctx, readings, voltages)
        for output, mark in marks.items():
            if readings[output] == "off":
                self.timer.verified_off(output, mark)
        if marks and (problem := self.timer.write_end_record()):
            notes.append(problem)
        if self._in_remote() in ctx.unit.notices:
            notes.append(self._in_remote())
        if self.off_caveat and "off" in readings.values():
            notes.append(self.off_caveat)
        return SafeReport(
            unit=self.unit.name,
            outputs=readings,
            details={o: f"reads {live} after the stop" for o, live in readings.items()},
            cannot_switch=list(self.fixed_outputs().values()),
            notes=[*notes, *voltages.values()],
        )

    def _look_further(
        self, ctx: SequenceContext, readings: dict[str, OutputState], notes: list[str]
    ) -> dict[str, str]:
        """What a stop could do without: what can turn an output on again, one error, and
        then the outputs again, into ``readings``, each with the voltage left on it, which
        falls until then. It gives way to another stop. If it cost a stop its link or got an
        odd answer, the next ones leave it out. Returns the lines on the voltage."""
        voltages, seen = {}, None
        if self._odd is None and not (ctx.set_aside or self._unanswered):
            self._unanswered = True  # until every reply has come
            with suppress(TurnOffFirst), ctx.optional_io([]):
                again = [
                    f"{line} can turn an output on again by itself. Stop it at the panel"
                    " or switch the supply off."
                    for line in _lines(self.restarters(ctx), TURNS_ON)
                ]
                error = self.read_error(ctx)
                for output, live in self._each(ctx, [*readings]):
                    readings[output] = live
                    if live == "off":
                        volts = self.read_measured(ctx, output, False).volts
                        if line := self._voltage_line(output, volts, None):
                            voltages[output] = line
                seen = again if error is None else [*again, error]
            self._unanswered = self._odd is not None
        if seen is None:
            # A family without any reads as much each time as with full.
            if not inherits(type(self), SupplyHooks, "restarters"):
                notes.append(
                    "This stop didn't read the voltage left on the outputs, nor what could"
                    f" turn one on again by itself. {self.unit.name}_status with full does."
                )
            return {}
        notes += seen
        return voltages

    def make_safe(self, ctx: SequenceContext) -> SafeReport:
        return self._turn_off(ctx, list(self.unit.limits))

    # The worker has opened the link again and asked who it is by then.
    emergency_off = make_safe

    @tool(name="output_off", title="Turn off supply outputs", effect=Effect.CONFIGURE)
    async def output_off(self, call: CallContext, args: TurnOffArgs) -> SafeReport:
        """Turn off one or more of the supply's outputs and check that each reads off.
        Omit channels to turn off all of them. This jumps the queue without asking, and
        works past leases, a restart and faults. If a named output doesn't read off, all
        of them get an OFF. The notes say what else can turn an output on again."""

        def stop(ctx: SequenceContext, named: list[str] | None) -> SafeReport:
            named = named or list(self.unit.limits)
            report = self._turn_off(ctx, named)
            if unasked:
                report.notes.append(
                    "One switch turns all outputs off, so this stop was for"
                    f" {listed(unasked)} too."
                )
            if left := [o for o in named if report.outputs[o] != "off"]:
                read = ", ".join(f"{o} reads {report.outputs[o]}" for o in left)
                # Each with a way out.
                why = self._unsure({o: report.outputs[o] for o in left})
                way = "" if len(why) == len(left) else f" {self.stop_failed()}"
                report.notes.append(f"{read} after this turn-off.{way}")
            return report

        channels, known = args.channels, [o.casefold() for o in self.unit.limits]
        asked = [name.strip().casefold() for name in channels or ()]
        unasked = []
        if self.one_switch and {*asked} & {*known}:  # from the moment it's accepted
            unasked = [o for o in self.unit.limits if o.casefold() not in asked]
            lacks = [n for n in channels if n.strip().casefold() not in known]
            channels = [*lacks, *self.unit.limits] if lacks else None
        return await self.own_stop(
            call, channels, self.unit.limits, stop, deadline_s=TURN_OFF_S
        )
