"""The supply class: its tools, the order of what they send, and every turn-off. A family
supplies the commands (``SupplyHooks``).

Each output has one switch, and somebody can press its key at any moment. So a reading
covers every output or leaves the others unknown, and off is only what read off."""

import json
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, suppress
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
from beamfind.limit_changes import FailedRaise
from beamfind.limits import NONE, ChannelPolicy, LimitsError
from beamfind.output import readings as output_readings
from beamfind.output.approved import ApprovedChange
from beamfind.service_timer import (
    OffMark,
    TimerBook,
    TimerHooks,
    _clock_text,
)
from beamfind.supply.approval import (
    SHUTOFFS,
    Ready,
    at,
    exact,
    ranges,
    shown,
    turn_on_notes,
    turned_on_notes,
)
from beamfind.supply.high_voltage import (
    crosses,
    high_voltage_refusal,
    high_voltage_text,
)
from beamfind.supply.hooks import SupplyHooks
from beamfind.supply.limits import (
    QUANTITIES,
    SUPPLY_LIMITS,
    SupplyModelRow,
    above_rating,
    resolved,
    unlimited,
)
from beamfind.supply.types import (
    MIN_TIMER_S,
    ConfigureArgs,
    ConfigureResult,
    Expect,
    OutputOnArgs,
    OutputOnResult,
    OutputStatus,
    PreviewOnArgs,
    PreviewOnResult,
    Quantity,
    SetLiveArgs,
    SetLiveResult,
    StatusArgs,
    SupplyStatus,
    Trip,
)
from beamfind.supply.voltage import voltage_line, voltage_unread
from beamfind.transports.base import AmbiguousIO, DeadlineExceeded, TransportError
from beamfind.words import listed
from beamfind.workers import Refused, SequenceContext, TurnOffFirst, UnitState

# Deadlines for a slow supply: every reading there is, and all that a stop sends.
READ_S = 60.0
TURN_OFF_S = 30.0
ERRORS_MAX = 25  # the most that a call takes from a supply's list
# What to say of something that can move an output by itself, by how it read.
# Why no ON and no live change goes out any more (``ApprovedChange.stop_line``).
TIMER_GONE = "The timer's deadline passed.", "The service timer stopped."
# Raised before the command they stopped went out.
NOT_SENT = (TurnOffFirst, ToolError, Refused, DeadlineExceeded)
MOVES = {"on": "is on", "unknown": "couldn't be read"}
TURNS_ON = {"on": "is on and", "unknown": "couldn't be read. If it's on, it"}


def _lines(found: Mapping[str, OutputState], words: Mapping[str, str]) -> list[str]:
    return [f"{what} {words[live]}" for what, live in found.items() if live != "off"]


@equipment_class
class SupplyDriver(SupplyHooks, Driver):
    """A bench supply with a switch for each output.

    After a lost reply the worker opens the link again for a stop and asks who it is
    (``InstrumentWorker._reopens``), so this class has no recovery of its own."""

    models: ClassVar[tuple[SupplyModelRow, ...]]
    maker: ClassVar[str]  # as people call it, such as "Rigol"
    instrument_label = "supply"
    output_bearing = True
    quarantine_exit = "safe"
    limits_model = SUPPLY_LIMITS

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
        for name in ("output_bearing", "quarantine_exit", "limits_model"):
            if getattr(cls, name) is not getattr(SupplyDriver, name):
                raise TypeError(f"a supply keeps the class's {name}")
        if cls.local_key is None or cls.no_class_requests is None:
            raise TypeError(
                "set local_key, and no_class_requests, since the class has no recovery"
            )
        if not isinstance(getattr(cls, "maker", None), str):
            raise TypeError("set maker, the maker's name as people say it")
        if not all(isinstance(row, SupplyModelRow) for row in cls.models):
            raise TypeError("models must contain SupplyModelRow entries")
        if inherits(cls, Driver, "check_wire"):
            raise TypeError("implement check_wire, to refuse what a model lacks")
        optional = ("restarters", "read_trips", "write_trip", "clear_trip")
        check_hooks(cls, SupplyHooks, (*SupplyHooks.__abstractmethods__, *optional))
        check_kept(
            cls,
            SupplyDriver,
            own_methods(SupplyDriver),
            "which belongs to the supply class: a family doesn't change it",
        )
        if tool_effects(cls) != tool_effects(SupplyDriver):
            raise TypeError("the supply class declares all supply tools")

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
        """Only an identified supply's ratings are known."""
        if self.row is None:
            return None
        if channel not in self.row.channels:
            return f"{channel}: a {self.row.idn_model} has no {channel}"
        if problem := above_rating(channel, policy, self.rated(channel)):
            return problem
        for quantity, unit in QUANTITIES:
            if self._cap(channel, quantity, policy) == 0:
                step = self.rated(channel).shutoffs[quantity].step
                return (
                    f"{channel}.supply_{quantity}_cap: the supply's own shutoff can't go"
                    f" below {step} {unit}"
                )
        return None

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

    def limit_notices(self) -> list[str]:
        found = []
        for output in self.unit.limits if self.row else ():
            policy, rated = self.policy(output), self.rated(output)
            if line := unlimited(output, policy, rated):
                found.append(line)
            if line := above_rating(output, policy, rated):  # it ends with the rating
                found.append(f"{line}, so {line.rpartition(', ')[2]} holds")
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
        ctx.record_remote("unknown")  # any query may take the panel

    def hand_back(self, ctx: SequenceContext) -> None:
        """The last thing sent, since the next query takes the panel again."""
        self.release_panel(ctx)
        ctx.skip_error_collection()
        ctx.record_remote("local")

    def _give_back(self, ctx: SequenceContext) -> None:
        """End a sequence with the panel back, held or not, unless a turn-off waits. A
        panel that may be in remote makes bench_status call every output unknown."""
        ctx.skip_error_collection()
        if self._set_up == ctx.unit.generation and not ctx.turn_off_waiting:
            self.hand_back(ctx)

    def _in_remote(self) -> str:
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
                way = (
                    f"Press {self.local_key} first if it's in remote, then turn that off at"
                    " the panel."
                )
            raise ToolError(
                f"Nothing was changed, as an output could move. {'. '.join(moving)}.",
                unit=unit,
                next_step=way,
            )

    def end_write(self, ctx: SequenceContext) -> None:
        """Read the errors, but before a turn-off that waits, or after a turn-off, ask
        nothing: a stop ends with its outputs."""
        if ctx.authority.route != "safe":
            with suppress(TurnOffFirst), ctx.optional_io([]):
                for text in [*self.collect_errors(ctx), *self._doubt()]:
                    ctx.note(text)
        self._give_back(ctx)

    def collect_errors(self, ctx: SequenceContext) -> list[str]:
        found = []
        while len(found) < ERRORS_MAX and (error := self.read_error(ctx)) is not None:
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

    def _withdraw(self, ctx: SequenceContext) -> None:
        """Take back what they read, by name, or an off would count if the link goes."""
        self._record(ctx, dict.fromkeys(self.unit.limits, "unknown"))

    def _read_one(self, ctx: SequenceContext, output: str) -> OutputState:
        """An output that reads on counts from here, even if the link goes next."""
        live = self.read_output(ctx, output)
        ctx.unit.read_outputs({output: live})
        return live

    def _read_outputs(self, ctx: SequenceContext) -> dict[str, OutputState]:
        readings = {output: self._read_one(ctx, output) for output in self.unit.limits}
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
        voltage on it. With full, also read what can change an output by itself."""
        unit = self.unit.name
        return await call.app.workers[unit].submit(
            lambda ctx: self._status(ctx, args.full),
            label=f"{unit}_status",
            authority=call.authority,
            writes=False,
            deadline_s=READ_S,
        )

    def _status(self, ctx: SequenceContext, full: bool) -> SupplyStatus:
        identity = ctx.unit.identity
        assert identity is not None
        movers = setup = self._odd = None
        try:
            with ctx.optional_io([]):
                outputs = {o: self._output_status(ctx, o) for o in self.unit.limits}
                if full:
                    movers = _lines(self.movers(ctx, list(outputs)), MOVES)
                    setup = self.connected(ctx).setup
                errors = self.collect_errors(ctx)
                if full and self._odd is None:
                    self._unanswered = False
        except TurnOffFirst:
            ctx.skip_error_collection()
            raise self._gave_way("status") from None
        self._give_back(ctx)
        left = {
            output: line
            for output, found in outputs.items()
            if found.output == "off"
            and (line := voltage_line(output, found.volts, found.volts_set))
        }
        self._record(ctx, {o: found.output for o, found in outputs.items()}, left)
        frozen = [ctx.frozen_notice] if ctx.frozen_notice else []
        return SupplyStatus(
            model=identity.row.idn_model,
            firmware=identity.firmware,
            serial=identity.serial,
            notices=[*ctx.unit.notices, *self.limit_notices(), *frozen],
            outputs=outputs,
            timers={o: view for o in outputs if (view := self.timer.view(o))},
            movers=movers,
            setup=setup,
            errors=errors,
            notes=[*left.values(), *self._doubt()],
        )

    def _output_status(self, ctx: SequenceContext, output: str) -> OutputStatus:
        live = self._read_one(ctx, output)
        volts_set, amps_set = self.read_setpoints(ctx, output)
        measured = self.read_measured(ctx, output, live == "on")
        return OutputStatus(
            output=live, volts_set=volts_set, amps_set=amps_set, **vars(measured)
        )

    def _gave_way(self, what: str) -> ToolError:
        unit = self.unit.name
        return ToolError(
            f"{self._went_first()}, so this {what} of {unit} stopped.",
            unit=unit,
            next_step=f"Once it has finished, call {unit}_status.",
        )

    def _went_first(self) -> str:
        views = {output: self.timer.view(output) for output in self.unit.limits}
        due = [output for output, view in views.items() if view and view["overdue"]]
        return f"{listed(due)}'s timer came due" if due else "A turn-off went first"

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
        return await call.app.workers[unit].submit(
            lambda ctx: self._configure(ctx, channel, wanted),
            label=f"{unit}_configure",
            authority=call.authority,
            writes=True,
            deadline_s=READ_S,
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
        step = getattr(self.rated(output), f"{quantity}_step")
        most = Decimal(str(getattr(self.ceilings(output), quantity)))
        asked = Decimal(str(value))
        if asked > most:
            raise ToolError(
                f"Nothing was sent: {asked} {quantity} is above {output}'s limit of"
                f" {most} {quantity}.",
                unit=self.unit.name,
                next_step=f"Choose at most {most}.",
            )
        target = asked // step * step
        if target != asked:
            notes.append(
                f"{output}'s {quantity} went down from {asked} to {target}, since they go"
                f" in steps of {step}."
            )
        return target

    def _read_now(self, ctx: SequenceContext, output: str) -> OutputState:
        live = self._read_one(ctx, output)
        if live != live_in(ctx.unit.snapshot, output):
            # Somebody has used the panel, so what the others read is out of date too.
            self._record(ctx, {output: live})
        return live

    def _require_off(self, ctx: SequenceContext, output: str) -> None:
        live, unit = self._read_now(ctx, output), self.unit.name
        if live != "off":
            change = (
                f"Change it with {unit}_set_live, or turn" if live == "on" else "Turn"
            )
            raise ToolError(
                f"Nothing was changed: {output} reads {live}, and only an output that"
                " reads off can be set.",
                unit=unit,
                next_step=f"{change} it off with {unit}_output_off first.",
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

    def _timer_problem(self) -> str | None:
        """Why no output may be turned on: nothing would turn it off at its deadline."""
        if self.timer is not None and not self.timer.is_stopped():
            return None
        unit = self.unit.name
        return (
            f"{unit}'s service timer has stopped, so no output can be turned on until the"
            f" service restarts. Turn off what's on with {unit}_output_off or bench_safe,"
            " then use bench_restart."
        )

    def _read_ready(self, ctx: SequenceContext, output: str) -> Ready:
        """What an output holds. Refused if anything of it couldn't be read, or if any
        answer so far was odd, since the link may then be a reply behind."""
        volts, amps = self.read_setpoints(ctx, output)
        trips = self.read_trips(ctx, output)
        self._refuse_unread(output, volts, amps, *chain(*trips.values()))
        policy = self.policy(output)
        caps = {quantity: self._cap(output, quantity, policy) for quantity in trips}
        return Ready(output, volts, amps, trips, caps)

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
        live, unit = self._read_now(ctx, output), self.unit.name
        if live != "off":
            way = f"{unit}_set_live changes an output that's on."
            raise ToolError(
                f"{output} reads {live}, and only an output that reads off is turned on.",
                unit=unit,
                next_step=way if live == "on" else f"Use {unit}_output_off first.",
            )
        one, limit = self._read_ready(ctx, output), self.ceilings(output)
        for quantity, symbol in QUANTITIES:
            value, most = getattr(one, quantity), getattr(limit, quantity)
            if value > most:
                raise ToolError(
                    f"{output} is set to {shown(value)} {symbol}, above its limit of"
                    f" {shown(most)} {symbol}.",
                    unit=unit,
                    next_step=f"Set at most {shown(most)} {symbol}.",
                )
        one.check_shutoffs(self.rated(output), self.local_key)
        return one

    def _approval(
        self, ctx: SequenceContext, found: Sequence[Ready], timer_s: float | str
    ) -> dict[str, Any]:
        """The arguments of a turn-on that the server words: what these outputs hold,
        and the text that the person approves."""
        lines = {one.output: self.policy(one.output)["high_voltage_v"] for one in found}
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
                maker=self.maker,
                untested=ctx.unit.identity.unconfirmed,
            ),
        }

    def _preview_on(
        self, ctx: SequenceContext, channels: list[str], timer_s: float | str
    ) -> PreviewOnResult:
        """Read what a turn-on would, and stop where it would."""
        self._odd = None
        found: list[Ready] = []
        try:
            with ctx.optional_io([]):
                if (blocked := self._timer_problem()) is None:
                    self._require_still(ctx, channels)
                    found = [self._ready(ctx, output) for output in channels]
        except TurnOffFirst:
            ctx.skip_error_collection()
            raise self._gave_way("preview") from None
        except ToolError as error:
            blocked = f"{error.what} {error.next_step}"
        self._give_back(ctx)
        arguments = None
        if found:
            given = self._approval(ctx, found, timer_s)
            arguments = OutputOnArgs(channels=channels, timer_s=timer_s, **given)
        return PreviewOnResult(
            arguments=arguments,
            blocked=blocked,
            shutoffs=[s for o in found for s in ranges(o, self.rated(o.output))],
        )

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
        reason. shutoffs says where the supply's own shutoffs may act, which the prompt
        leaves out, so tell the user if that matters for their circuit."""
        unit, timer_s = self.unit.name, args.timer_s
        channels = self._named(args.channels)
        if timer_s is None:
            timer_s = max(MIN_TIMER_S, float(self.unit.timer_default_s))
        return await call.app.workers[unit].submit(
            lambda ctx: self._preview_on(ctx, channels, timer_s),
            label=f"{unit}_preview_output_on",
            authority=call.authority,
            writes=False,
            deadline_s=READ_S,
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
                "serial": ctx.unit.identity.serial,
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
            with change, self._changing(ctx, outputs) as errors:
                for text in errors:
                    ctx.note(text)
                yield change
        except TurnOffFirst:
            raise self._gave_way(what) from None
        except TransportError as error:
            if change.op_id is not None:
                way = f"{self.unit.name}_output_off"
                error.add_note(f"{listed(outputs)} may be on. Use {way}.")
            raise

    def _set_shutoffs(self, ctx: SequenceContext, one: Ready, cleared: list) -> None:
        """Set what has to change and read it back. Only then clear what has tripped, as
        the cause should be gone by then (DP800 PG p. 2-55)."""
        output, now, then = one.output, one.trips, one.after
        kept = {q: trip._replace(tripped=now[q].tripped) for q, trip in then.items()}
        if kept != now:
            with self._energizing(ctx):
                for quantity, trip in kept.items():
                    if trip != now[quantity]:
                        self.write_trip(ctx, output, quantity, trip.level)
            self._check_trips(ctx, output, kept)
        if then != kept:
            with self._energizing(ctx), ctx.optional_io(cleared):
                for quantity, trip in then.items():
                    if trip != kept[quantity]:
                        self.clear_trip(ctx, output, quantity)
            self._check_trips(ctx, output, then)

    def _check_trips(
        self, ctx: SequenceContext, output: str, wanted: Mapping[Quantity, Trip]
    ) -> None:
        held = self.read_trips(ctx, output)
        self._refuse_unread(output, *chain(*held.values()))
        for quantity, trip in wanted.items():
            if held[quantity] != trip:
                name, unit, _ = SHUTOFFS[quantity]
                now, should = (
                    f"{shown(t.level)} {unit}, {t.on}{', tripped' if t.tripped else ''}"
                    for t in (held[quantity], trip)
                )
                raise ToolError(
                    f"{output}'s {name} reads {now}. It should be {should}."
                )

    def _switch_on(
        self, ctx: SequenceContext, change: ApprovedChange, found: Sequence[Ready]
    ) -> OutputOnResult | FailedRaise:
        """After the commit: the shutoffs, one more look at each output, then the ONs
        with nothing asked in between.

        ``failed`` drops the timers, so it's only for a call that sent neither an ON nor
        a clear: that a clear leaves the output off is one sentence in a manual."""
        outputs, unit = [one.output for one in found], self.unit.name
        cleared, sent, stopped = [], [], ""
        try:
            for one in found:
                self._set_shutoffs(ctx, one, cleared)
            for one in found:
                live = self._read_one(ctx, one.output)
                held = live, *self.read_setpoints(ctx, one.output)
                self._refuse_unread(one.output, *held)
                if held != ("off", one.volts, one.amps):
                    raise ToolError(
                        f"{one.output} isn't off and set as approved any more."
                    )
            stopped = change.stop_line(*TIMER_GONE)
            if not stopped:
                with self._energizing(ctx), ctx.optional_io(sent):
                    self.send_on(ctx, outputs)
        except NOT_SENT as error:
            stopped = self._why(error)
        if sent:
            went = outputs[: len(sent)] if stopped else outputs
            return self._read_after_on(ctx, change, outputs, went, stopped)
        change.outcome("unknown" if cleared else "failed", {"reason": stopped})
        what = f"Nothing was turned on. {stopped}"
        if any(one.after != one.trips for one in found):
            what += " The supply's own shutoffs may be set by now."
        with suppress(TurnOffFirst):
            # Unknown since the commit, and bench_status would go on saying so.
            readings = {} if self._odd else self._read_outputs(ctx)
            if on := [output for output in outputs if readings.get(output) == "on"]:
                what += f" {listed(on)} reads on. Turn it off with {unit}_output_off."
        way = f"{unit}_preview_output_on proposes a new call."
        return FailedRaise(ToolError(what, unit=unit, next_step=way))

    def _why(self, error: Exception) -> str:
        """Why a command wasn't sent, from one of the ``NOT_SENT`` errors."""
        if isinstance(error, TurnOffFirst):
            return f"{self._went_first()}."
        return error.what if isinstance(error, ToolError) else f"{error}."

    def _read_after_on(
        self,
        ctx: SequenceContext,
        change: ApprovedChange,
        outputs: list[str],
        went: list[str],
        stopped: str,
    ) -> OutputOnResult | FailedRaise:
        """Done only if every output reads on and no shutoff says that it tripped: no
        guide says what the switch reads after a trip. ``went`` were sent an ON, and
        ``stopped`` is why the rest weren't."""
        unit, measured, tripped = self.unit.name, {}, {}
        change.outcome("unknown", {"reason": stopped or "not read after the ON"})
        try:
            readings = self._read_outputs(ctx)
            for output in outputs:
                on = readings[output] == "on"
                measured[output] = self.read_measured(ctx, output, on)
                trips = self.read_trips(ctx, output)
                tripped[output] = [
                    SHUTOFFS[q][0] for q, t in trips.items() if t.tripped
                ]
        except TurnOffFirst:
            what = (
                f"{listed(went)} may be on. {self._went_first()}, so nothing was read."
            )
            way = f"Once it has finished, call {unit}_status."
            return FailedRaise(ToolError(what, unit=unit, next_step=way))
        on = [output for output in outputs if readings[output] == "on"]
        doubt = stopped or self._odd or any(tripped.values())
        # Done would also drop an earlier timer whose turn-off is waiting by now.
        if on == outputs and not (doubt or ctx.turn_off_waiting):
            change.outcome("done", {"outputs": readings})
        owners = dict.fromkeys(on, change.op_id)
        ctx.unit.turned_on_by = {**ctx.unit.turned_on_by, **owners}
        return OutputOnResult(
            op_id=change.op_id,
            outputs=readings,
            measured=measured,
            timer_s=change.plan.timer_s,
            deadline=self._deadline(change),
            notes=turned_on_notes(
                {output: readings[output] for output in outputs},
                tripped,
                stopped,
                f"{unit}_output_off",
                timed=change.plan.deadline is not None,
            ),
        )

    @staticmethod
    def _deadline(change: ApprovedChange) -> str | None:
        wall = change.plan.deadline_wall
        return None if wall is None else _clock_text(wall)

    async def _approved(self, call: CallContext, name: str, sequence: Callable) -> Any:
        """Run a call that the user approved, and raise the failure if it returned one."""
        unit = self.unit.name
        result = await call.app.workers[unit].submit(
            sequence,
            label=f"{unit}_{name}",
            authority=call.authority,
            writes=True,
            deadline_s=READ_S,
        )
        if isinstance(result, FailedRaise):
            for note in result.notes:
                result.error.add_note(note)
            raise result.error
        return result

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
        outputs = self._named(args.channels)
        if problem := self._timer_problem():
            raise ToolError(problem, unit=self.unit.name)
        return await self._approved(
            call, "output_on", lambda ctx: self._output_on(ctx, args, outputs)
        )

    # Changing an output that's on

    def _read_live(self, ctx: SequenceContext, output: str, expect: Expect) -> Ready:
        """An output as a live change needs it: on, set as approved, with no trip."""
        live, unit = self._read_now(ctx, output), self.unit.name
        problem = f"{output} reads {live}, not on."
        if live == "on":
            one = self._read_ready(ctx, output)
            held, trips = Expect(volts=one.volts, amps=one.amps), one.trips.values()
            if held == expect and not any(trip.tripped for trip in trips):
                return one
            problem = (
                f"{output} is {at(one.volts, one.amps)}, not as expect_before says."
            )
            if held == expect:
                problem = f"{output} reads on, though a shutoff of its own tripped."
        raise ToolError(
            f"Nothing was changed. {problem}",
            unit=unit,
            next_step=f"{unit}_status reads it again.",
        )

    def _set_live(
        self,
        ctx: SequenceContext,
        args: SetLiveArgs,
        output: str,
        wanted: Mapping[Quantity, float],
    ) -> SetLiveResult | FailedRaise:
        """Read, commit and start the new timer. Then write, what goes down first, so that
        no pair in between is above the one before or the one approved. Never an ON."""
        unit, notes, sent, stopped = self.unit.name, [], [], ""
        with self._approving(ctx, [output], "change") as change:
            before = self._read_live(ctx, output, args.expect_before)
            targets = {q: self._target(output, q, v, notes) for q, v in wanted.items()}
            after = replace(before, **{q: float(v) for q, v in targets.items()})
            after.check_shutoffs(self.rated(output), self.local_key)
            line = self._approval(ctx, [after], args.timer_s)["high_voltage"]
            if problem := high_voltage_refusal(line, args.high_voltage, armed=False):
                raise ToolError(f"Nothing was changed. {problem}", unit=unit)
            detail = {**args.model_dump(), "serial": ctx.unit.identity.serial}
            values = {output: ChannelLimit(volts=after.volts, amps=after.amps)}
            change.commit(self.timer.plan([output], args.timer_s), detail, values)
            try:
                for quantity in sorted(
                    targets, key=lambda q: getattr(after, q) > getattr(before, q)
                ):
                    if stopped := change.stop_line(*TIMER_GONE):
                        break
                    value = getattr(after, quantity)
                    with ctx.optional_io(sent):
                        self.write_setpoint(ctx, output, quantity, value)
                if not stopped:
                    live = self._read_outputs(ctx)[output]
                    held = self.read_setpoints(ctx, output)
                    measured = self.read_measured(ctx, output, live == "on")
                    trips = self.read_trips(ctx, output)
                    self._refuse_unread(output, live, *held, *chain(*trips.values()))
            except NOT_SENT as error:
                stopped = self._why(error)
            if not sent:
                change.outcome("failed", {"reason": stopped})
                what = f"Nothing was changed. {stopped}"
                return FailedRaise(ToolError(what, unit=unit))
            what = f"{output} may have changed already. {stopped}"
            if not stopped:
                what = f"{output} reads {live} after the change, {at(*held)}."
                tripped = [SHUTOFFS[q][0] for q, trip in trips.items() if trip.tripped]
                if live == "on" and held == (after.volts, after.amps) and not tripped:
                    if not ctx.turn_off_waiting:
                        change.outcome("done", {output: held})
                    owners = {**ctx.unit.turned_on_by, output: change.op_id}
                    ctx.unit.turned_on_by = owners
                    return SetLiveResult(
                        channel=output,
                        volts=held[0],
                        amps=held[1],
                        op_id=change.op_id,
                        measured=measured,
                        timer_s=args.timer_s,
                        deadline=self._deadline(change),
                        notes=notes,
                    )
                what += f" Its {listed(tripped)} tripped." if tripped else ""
            raise ToolError(what, unit=unit, next_step=f"Check {unit}_status.")

    @tool(
        name="set_live",
        title="Change a live supply output",
        effect=Effect.ENERGIZE,
        armable=False,
    )
    async def set_live(self, call: CallContext, args: SetLiveArgs) -> SetLiveResult:
        """Change the volts, the amps or both of a supply output that's on, and set or
        remove its timer.
        The user approves each call. Give only what changes, last, and what the output
        is set to now as expect_before. The new timer takes the old one's place. A value
        between two of the supply's steps goes down to the lower one. This never turns
        an output on, and never changes the supply's own shutoffs."""
        [output] = self._named([args.channel])
        wanted = args.model_dump(include={"volts", "amps"}, exclude_none=True)
        problem = None if wanted else "Give volts, amps or both."
        if problem := problem or self._timer_problem():
            raise ToolError(problem, unit=self.unit.name)
        return await self._approved(
            call, "set_live", lambda ctx: self._set_live(ctx, args, output, wanted)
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
            self.unit.instrument_serial,
            self.unit.limits,
            state_dir,
            instrument=self.instrument_label,
            off_tool=f"{unit}_output_off",
            on_update=lambda: output_readings.refresh_timers(state, self.timer),
            **given,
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
        """The timer's own turn-off (``ChannelTurnOff``). After a lost reply it does the
        same as ever, whatever ``emergency`` says: before it runs, the worker has opened
        the link again and asked who is there."""
        return self._turn_off(ctx, [channel], sending).outputs[channel]

    def _clean_stop(self, ctx: SequenceContext) -> bool:
        """Turn off what has a timer pending. An output on without one was left on by
        choice, or turned on at the panel."""
        timed = [o for o in self.unit.limits if self.timer.pending_op(o) is not None]
        if timed:
            self._turn_off(ctx, timed)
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
        everything, stopped = list(self.unit.limits), named
        notes: list[str] = []
        marks: dict[str, OffMark] = {}

        def send_off(outputs: list[str]) -> dict[str, OutputState]:
            self._withdraw(ctx)
            if sending is not None:
                with sending():
                    self.send_off(ctx, outputs)
            else:
                if self.timer is not None:
                    marks.update({o: self.timer.before_off(o) for o in outputs})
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
        self._record(ctx, readings, voltages)
        for output, mark in marks.items():
            if readings[output] == "off":
                self.timer.verified_off(output, mark)
        if marks and (problem := self.timer.write_end_record()):
            notes.append(problem)
        if self._in_remote() in ctx.unit.notices:
            notes.append(self._in_remote())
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
        """What a stop could do without: the voltage left on the outputs, what can turn
        one on again, one error, and then the outputs again, into ``readings``. It gives
        way to another stop. If it cost a stop its link or got an odd answer, the next
        ones leave it out. Returns the lines on the voltage."""
        voltages, seen = {}, None
        if self._odd is None and not (ctx.set_aside or self._unanswered):
            self._unanswered = True  # until every reply has come
            with suppress(TurnOffFirst), ctx.optional_io([]):
                for output in [o for o, live in readings.items() if live == "off"]:
                    volts = self.read_measured(ctx, output, False).volts
                    if line := voltage_line(output, volts, None):
                        voltages[output] = line
                again = [
                    f"{line} can turn an output on again by itself. Stop it at the panel"
                    " or switch the supply off."
                    for line in _lines(self.restarters(ctx), TURNS_ON)
                ]
                error = self.read_error(ctx)
                for output in readings:
                    readings[output] = self._read_one(ctx, output)
                seen = again if error is None else [*again, error]
            self._unanswered = self._odd is not None
        if seen is None:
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
            if left := [o for o in named if report.outputs[o] != "off"]:
                read = ", ".join(f"{o} reads {report.outputs[o]}" for o in left)
                report.notes.append(f"{read} after this turn-off. {self.stop_failed()}")
            return report

        return await self.own_stop(
            call, args.channels, self.unit.limits, stop, deadline_s=TURN_OFF_S
        )
