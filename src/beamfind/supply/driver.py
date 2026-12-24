"""The supply class: its tools, the order of what they send, and every turn-off. A family
supplies the commands (``SupplyHooks``).

Each output has one switch, and somebody can press its key at any moment. So a reading
covers every output or leaves the others unknown, and off is only what read off."""

import time
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, suppress
from decimal import Decimal
from pathlib import Path
from typing import Any, ClassVar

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
from beamfind.limits import ChannelPolicy, LimitsError
from beamfind.output import readings as output_readings
from beamfind.service_timer import OffMark, TimerBook, TimerHooks
from beamfind.supply.hooks import SupplyHooks
from beamfind.supply.limits import (
    SUPPLY_LIMITS,
    SupplyModelRow,
    above_rating,
    resolved,
    unlimited,
)
from beamfind.supply.types import (
    ConfigureArgs,
    ConfigureResult,
    OutputStatus,
    Quantity,
    StatusArgs,
    SupplyStatus,
)
from beamfind.supply.voltage import voltage_line, voltage_unread
from beamfind.transports.base import AmbiguousIO
from beamfind.words import listed
from beamfind.workers import SequenceContext, TurnOffFirst, UnitState

# Deadlines for a slow supply: every reading there is, and all that a stop sends.
READ_S = 60.0
TURN_OFF_S = 30.0
ERRORS_MAX = 25  # the most that a call takes from a supply's list
# What to say of something that can move an output by itself, by how it read.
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
        if not all(isinstance(row, SupplyModelRow) for row in cls.models):
            raise TypeError("models must contain SupplyModelRow entries")
        if inherits(cls, Driver, "check_wire"):
            raise TypeError("implement check_wire, to refuse what a model lacks")
        check_hooks(cls, SupplyHooks, (*SupplyHooks.__abstractmethods__, "restarters"))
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
        return above_rating(channel, policy, self.rated(channel))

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
        """Before a write, everything that can change an output by itself must be off:
        with tracking, a setting for one output also goes to another."""
        self._odd = None
        if turning_off:
            return []
        unit = self.unit.name
        with ctx.optional_io([]):
            errors = self.collect_errors(ctx)
            found = self.movers(ctx)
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
        return [f"In the error list before this call: {text}" for text in errors]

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
                    movers = _lines(self.movers(ctx), MOVES)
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
            f"A turn-off went first, so this {what} of {unit} stopped.",
            unit=unit,
            next_step=f"Once it has finished, call {unit}_status.",
        )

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
                with self.write_sequence(ctx) as found, ctx.optional_io([]):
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

    def _require_off(self, ctx: SequenceContext, output: str) -> None:
        live = self._read_one(ctx, output)
        if live != live_in(ctx.unit.snapshot, output):
            # Somebody has used the panel, so what the others read is out of date too.
            self._record(ctx, {output: live})
        if live != "off":
            raise ToolError(
                f"Nothing was changed: {output} reads {live}, and only an output that"
                " reads off can be set.",
                unit=self.unit.name,
                next_step=f"Turn it off with {self.unit.name}_output_off first.",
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
        """The timer's own turn-off (``ChannelTurnOff``). It is no other in an emergency:
        the worker has opened the link again by then."""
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
