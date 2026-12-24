"""The supply class: its tools, the order of what they send, and every turn-off. A family
supplies the commands (``SupplyHooks``).

Each output has one switch, and somebody can press its key at any moment. So a reading
covers every output or leaves the others unknown, and off is only what read off."""

import time
from collections.abc import Callable, Mapping
from contextlib import nullcontext, suppress
from decimal import Decimal
from typing import ClassVar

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
from beamfind.limits import ChannelPolicy, LimitsError, LimitsModel
from beamfind.output import readings as output_readings
from beamfind.supply.hooks import SupplyHooks
from beamfind.supply.limits import (
    SUPPLY_FIELDS,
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
from beamfind.supply.voltage import voltage_line
from beamfind.transports.base import AmbiguousIO
from beamfind.words import listed
from beamfind.workers import Health, SequenceContext, TurnOffFirst, UnitState

# Deadlines for a slow supply: every reading there is, and all that a stop sends.
READ_S = 60.0
TURN_OFF_S = 30.0
# What to say of something that can move an output by itself, by how it read.
MOVES = {"on": "is on", "unknown": "couldn't be read"}
_TURNS_ON = "can turn an output on again by itself. Stop it at the panel or switch the supply off."
TURNS_ON = {
    "on": f"is on and {_TURNS_ON}",
    "unknown": f"couldn't be read. If it's on, it {_TURNS_ON}",
}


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
    limits_model = LimitsModel(SUPPLY_FIELDS, caps=frozenset())

    # The model identified last. It outlives the connection: the limits go by it.
    row: SupplyModelRow | None = None
    # The connection ``on_connect`` ran on. Before that, nothing gives the panel back.
    _set_up: int | None = None
    # The first reply of the wrong form in this sequence, in words (``misread``).
    _odd: str | None = None
    # Whether a stop's last reads began and never all came. If one of them can't be
    # answered, asking again would cost every later stop its link.
    _unanswered = False

    @classmethod
    def check_class(cls) -> None:
        for name in ("output_bearing", "quarantine_exit", "limits_model"):
            if getattr(cls, name) is not getattr(SupplyDriver, name):
                raise TypeError(f"a supply keeps the class's {name}")
        if cls.local_key is None or cls.no_class_requests is None:
            raise TypeError(
                "set local_key, which people press to use the panel, and"
                " no_class_requests, since the class leaves a lost link to the worker"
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
                f"Beamfind hasn't identified {unit} yet, so it doesn't know what its"
                " outputs are rated for.",
                unit=unit,
                next_step=f"call {unit}_status, which identifies it",
            )
        rated = self.rated(channel)
        limit = resolved(policy, rated)
        volts, amps = min(limit.volts, rated.volts), min(limit.amps, rated.amps)
        return ChannelLimit(volts=volts, amps=amps)

    def limit_notices(self) -> list[str]:
        return [
            line
            for output in (self.unit.limits if self.row else ())
            for says in (unlimited, above_rating)
            if (line := says(output, self.policy(output), self.rated(output)))
        ]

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
        if turning_off:
            return []
        self._odd = None
        with ctx.optional_io([]):
            errors = self.read_errors(ctx)
            moving = _lines(self.movers(ctx), MOVES)
        if self._odd is None:
            self._unanswered = False
        if moving:
            raise ToolError(
                f"Nothing was changed. {'. '.join(moving)}, so an output could change by"
                " itself.",
                unit=self.unit.name,
                next_step=f"Press {self.local_key} first if it's in remote, then turn"
                " that off at the panel.",
            )
        return [f"In the error list before this call: {text}" for text in errors]

    def end_write(self, ctx: SequenceContext) -> None:
        """Read the errors within the sequence, so that a link lost here leaves no
        reading of off beside it. Before a turn-off that waits, nothing is asked."""
        stopping = ctx.authority.route == "safe"
        try:
            with nullcontext() if stopping else ctx.optional_io([]):
                errors = self.read_errors(ctx)
        except TurnOffFirst:
            errors = []
        for text in errors:
            ctx.note(text)
        ctx.skip_error_collection()

    def collect_errors(self, ctx: SequenceContext) -> list[str]:
        return self.read_errors(ctx)

    # What the outputs read

    def misread(self, entry_id: str, reply: str) -> None:
        self._odd = self._odd or f"{self.unit.name} answered {entry_id} with {reply!r}"

    def _doubt(self) -> list[str]:
        """What to say of values that stand, though a reply had the wrong form."""
        if self._odd is None:
            return []
        return [f"{self._odd}. Values read after it may belong to another question."]

    def _record(
        self,
        ctx: SequenceContext,
        readings: Mapping[str, OutputState],
        voltages: Mapping[str, str] | None = None,
    ) -> None:
        """Store fresh readings, with every other output unknown, and what to say of
        the voltage on those that are off."""
        output_readings.store(
            ctx.unit, self.unit.limits, readings, None, time.time(), whole=True
        )
        if voltages:
            ctx.unit.snapshot = {**ctx.unit.snapshot, "voltage_lines": dict(voltages)}

    def _withdraw(self, ctx: SequenceContext) -> None:
        """What the outputs read no longer holds. Each is named, or an earlier off would
        still count once the link is lost."""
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
        """The outputs and nothing else. An error in the list waits for a call. The
        panel goes back at once: the worker's own hand-back would come while the check
        before a restart looks whether anything still runs."""
        snapshot = None if ctx.turn_off_waiting else self.snapshot(ctx)
        if snapshot and self._set_up == ctx.unit.generation:
            self.hand_back(ctx)
        ctx.skip_error_collection()
        return snapshot

    def busy_reasons(self, state: UnitState, *, trust_off: bool = True) -> list[str]:
        """Each output unless it is off, with the way out. Without ``trust_off``
        (``idle_read``) an off counts as unknown."""
        unit = self.unit.name
        reasons = [] if state.unreachable else super().busy_reasons(state)
        way = f"{unit}_output_off or bench_safe turns it off and reads it again"
        if state.health is Health.OK:
            way = f"{unit}_status reads it again, and {unit}_output_off turns it off"
        busy = output_readings.not_idle(state, self.unit.limits, trust_off=trust_off)
        for output, live in busy.items():
            found = f"last read {live}"
            if live == "off":
                found = "unknown, since its key may have been pressed after that"
            reasons.append(f"{unit} {output} {found}: {way}")
        return reasons

    @tool(name="status", title="Supply status", effect=Effect.PASSIVE)
    async def status(self, call: CallContext, args: StatusArgs) -> SupplyStatus:
        """Read each output's switch, its settings and what it gives.
        Null readings are unknown, and an output is off only if it reads off. The notes
        say if an output that's off still has voltage on it. With full, also read what
        can change an output by itself, such as a timer set at the panel."""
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
                errors = self.read_errors(ctx)
        except TurnOffFirst:
            raise self._gave_way("status") from None
        finally:
            ctx.skip_error_collection()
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
        wanted = {
            q: v for q in ("volts", "amps") if (v := getattr(args, q)) is not None
        }
        if args.output not in self.unit.limits or not wanted:
            raise ToolError(
                f"Give an output of {unit}, {listed(self.unit.limits, 'or')}, and volts,"
                " amps or both.",
                unit=unit,
            )
        return await call.app.workers[unit].submit(
            lambda ctx: self._configure(ctx, args.output, wanted),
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
            output=output, volts=volts, amps=amps, notes=[*found, *notes]
        )

    def _target(
        self, output: str, quantity: Quantity, value: float, notes: list[str]
    ) -> Decimal:
        """What to send for ``value``. The limit holds for both, so that rounding never
        brings a value under it."""
        step = getattr(self.rated(output), f"{quantity}_step")
        most = Decimal(str(getattr(self.ceilings(output), quantity)))
        asked = Decimal(str(value))
        target = asked // step * step
        if max(asked, target) > most:
            raise ToolError(
                f"Nothing was sent: {asked} {quantity} is above {output}'s limit of"
                f" {most} {quantity}.",
                unit=self.unit.name,
                next_step=f"Choose at most {most}.",
            )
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

    # Turning off. Nothing refuses it.

    def _turn_off(self, ctx: SequenceContext, named: list[str]) -> SafeReport:
        """Every turn-off, bench_safe's too. The OFFs go out before anything is asked,
        and off is only what reads off after the last of them."""
        everything = list(self.unit.limits)
        notes: list[str] = []
        reads_on = not (ctx.set_aside or self._unanswered)
        self._odd = None
        with self.write_sequence(ctx, turning_off=True):
            self._withdraw(ctx)
            self.send_off(ctx, named)
            readings = self._read_outputs(ctx)
            if left := [output for output in named if readings[output] != "off"]:
                # One output can hold another on.
                self._withdraw(ctx)
                self.send_off(ctx, everything)
                readings = self._read_outputs(ctx)
                others = [output for output in everything if output not in named]
                notes.append(
                    f"{listed(left)} didn't read off after the first OFF, so every"
                    f" output got another{f', {listed(others)} too' if others else ''}."
                )
            if self._odd is None and not (
                reads_on and self._read_on(ctx, readings, notes)
            ):
                notes.append(
                    "This stop didn't read the voltage left on the outputs, nor what"
                    " could turn one on again by itself."
                )
        if self._odd is not None:
            # The link may be a reply behind. The worker opens it again for one more try.
            readings = dict.fromkeys(everything, "unknown")
            self._withdraw(ctx)
            notes = [f"{self._odd}, so none of its answers counts."]
            with suppress(AmbiguousIO):
                ctx.poison(self._odd)
        elif all(live == "off" for live in readings.values()):
            ctx.unit.off_verified = True
        if self._in_remote() in ctx.unit.notices:
            notes.append(self._in_remote())
        return SafeReport(
            unit=self.unit.name,
            outputs=readings,
            details={o: f"reads {live} after its OFF" for o, live in readings.items()},
            cannot_switch=list(self.fixed_outputs().values()),
            notes=notes,
        )

    def _read_on(
        self,
        ctx: SequenceContext,
        readings: Mapping[str, OutputState],
        notes: list[str],
    ) -> bool:
        """What a stop could do without: the voltage left on its outputs, and what can
        turn one on again. Returns whether it was all asked."""
        self._unanswered = True  # until every reply has come
        left, again = {}, {}
        try:
            with ctx.optional_io([]):
                for output in [o for o, live in readings.items() if live == "off"]:
                    volts = self.read_measured(ctx, output, False).volts
                    if line := voltage_line(output, volts, None):
                        left[output] = line
                if self._odd is None:
                    again = self.restarters(ctx)
        except TurnOffFirst:
            self._unanswered = False
            return False
        self._unanswered = self._odd is not None
        self._record(ctx, readings, left)
        notes += left.values()
        notes += _lines(again, TURNS_ON)
        return True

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
                ctx.note(f"{read} after this turn-off. {self.stop_failed()}")
            return report

        return await self.own_stop(
            call, args.channels, self.unit.limits, stop, deadline_s=TURN_OFF_S
        )
