"""The supply class: its tools, the order of what they send, and every turn-off. A family
supplies the commands (``SupplyHooks``).

Each output has one switch, and somebody can press its key at any moment. So a reading
covers every output or leaves the others unknown, and off is only what read off."""

import time
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from decimal import Decimal
from typing import ClassVar

from beamfind.arming import LevelRange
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
    Rating,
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
from beamfind.words import listed
from beamfind.workers import Health, SequenceContext, TurnOffFirst, UnitState

# A whole read of a slow supply: every output, and all that can change one by itself.
READ_S = 60.0
# Every OFF twice, every reading that a stop makes and the errors, with room to spare.
TURN_OFF_S = 30.0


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
    # The connection that ``on_connect`` ran on. Before that, nothing gives the panel
    # back.
    _set_up: int | None = None

    @classmethod
    def check_class(cls) -> None:
        if hasattr(SupplyDriver, "model"):
            raise TypeError("only a family may declare a supply model")
        if not cls.output_bearing or cls.quarantine_exit != "safe":
            raise TypeError(
                "a supply has outputs and leaves quarantine through bench_safe"
            )
        if cls.limits_model is not SupplyDriver.limits_model:
            raise TypeError("supplies share the limits_model of volts and amps")
        if cls.local_key is None or cls.no_class_requests is None:
            raise TypeError(
                "set local_key, which people press to use the panel, and"
                " no_class_requests, since the class leaves a lost link to the worker"
            )
        if not all(isinstance(row, SupplyModelRow) for row in cls.models):
            raise TypeError("models must contain SupplyModelRow entries")
        if inherits(cls, Driver, "check_wire"):
            raise TypeError(
                "the family must implement check_wire, to refuse what a model lacks"
            )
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

    def _rating(self, output: str) -> Rating:
        rated = self.rated(output)
        return rated.volts, rated.amps

    def check_policy(self, channel: str, policy: ChannelPolicy) -> str | None:
        """Only an identified supply's ratings are known."""
        if self.row is None:
            return None
        if channel not in self.row.channels:
            return f"{channel}: a {self.row.idn_model} has no {channel}"
        return above_rating(channel, policy, self._rating(channel))

    def resolve(self, channel: str, policy: ChannelPolicy) -> ChannelLimit | LevelRange:
        """Never above the rating, since the file's limits are older than the identity."""
        if self.row is None:
            unit = self.unit.name
            raise ToolError(
                f"Beamfind hasn't identified {unit} yet, so it doesn't know what its"
                " outputs are rated for.",
                unit=unit,
                next_step=f"call {unit}_status, which identifies it",
            )
        rating = self._rating(channel)
        limit = resolved(policy, rating)
        return ChannelLimit(
            volts=min(limit.volts, rating[0]), amps=min(limit.amps, rating[1])
        )

    def limit_notices(
        self, *, policies: Mapping[str, ChannelPolicy] | None = None
    ) -> list[str]:
        if self.row is None:
            return []
        found = []
        for output in self.unit.limits:
            policy = self.policy(output) if policies is None else policies[output]
            rating = self._rating(output)
            found += [
                unlimited(output, policy, rating),
                above_rating(output, policy, rating),
            ]
        return [line for line in found if line is not None]

    # The connection and the panel

    def on_connect(self, ctx: SequenceContext) -> None:
        ctx.unit.connection_notes.extend(self.connected(ctx).first)
        self._set_up = ctx.unit.generation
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
        ctx.edit_notices(lambda notices: [n for n in notices if n != self._in_remote()])

    def _in_remote(self) -> str:
        return (
            f"{self.unit.name} may still be in remote. Press {self.local_key} at the"
            " supply to use its keys."
        )

    def begin_write(
        self, ctx: SequenceContext, *, turning_off: bool = False
    ) -> list[str]:
        """Before a write, everything that can change an output by itself must be off:
        with tracking, a setting for one output also goes to another."""
        if turning_off:
            return []
        with ctx.optional_io([]):
            errors = self.read_errors(ctx)
            moving = self.movers(ctx)
        if moving:
            unit = self.unit.name
            raise ToolError(
                f"Nothing was changed. {'. '.join(moving)}, so an output of {unit} could"
                " change by itself.",
                unit=unit,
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

    def _read_outputs(self, ctx: SequenceContext) -> dict[str, OutputState]:
        readings: dict[str, OutputState] = {}
        try:
            for output in self.unit.limits:
                readings[output] = self.read_output(ctx, output)
        finally:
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
        try:
            if ctx.turn_off_waiting:
                return None
            snapshot = self.snapshot(ctx)
            if self._set_up == ctx.unit.generation:
                self.hand_back(ctx)
            return snapshot
        finally:
            ctx.skip_error_collection()

    def busy_reasons(self, state: UnitState, *, trust_off: bool = True) -> list[str]:
        """Each output unless it is off, with the way out. Without ``trust_off``
        (``idle_read``) an off counts as unknown."""
        unit = self.unit.name
        reasons = [] if state.unreachable else super().busy_reasons(state)
        way = f"{unit}_status reads it again, and {unit}_output_off turns it off"
        if state.health is Health.QUARANTINED:
            way = (
                f"the supply is set aside after a fault, and {unit}_output_off or"
                " bench_safe turns it off and reads it again"
            )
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
        movers = setup = None
        try:
            with ctx.optional_io([]):
                outputs = {o: self._output_status(ctx, o) for o in self.unit.limits}
                if full:
                    movers = self.movers(ctx)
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
        notices = [*ctx.unit.notices, *self.limit_notices()]
        if ctx.frozen_notice:
            notices.append(ctx.frozen_notice)
        return SupplyStatus(
            model=identity.row.idn_model,
            firmware=identity.firmware,
            serial=identity.serial,
            notices=notices,
            outputs=outputs,
            movers=movers,
            setup=setup,
            errors=errors,
            notes=list(left.values()),
        )

    def _output_status(self, ctx: SequenceContext, output: str) -> OutputStatus:
        live = self.read_output(ctx, output)
        volts_set, amps_set = self.read_setpoints(ctx, output)
        measured = self.read_measured(ctx, output, live == "on")
        return OutputStatus(
            output=live,
            volts_set=volts_set,
            amps_set=amps_set,
            volts=measured.volts,
            amps=measured.amps,
            watts=measured.watts,
            regulation=measured.regulation,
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
                    for quantity, (value, _) in targets.items():
                        self.write_setpoint(ctx, output, quantity, float(value))
                    volts, amps = self.read_setpoints(ctx, output)
            except TurnOffFirst:
                raise self._gave_way("change") from None
        held = {"volts": volts, "amps": amps}
        for quantity, (value, step) in targets.items():
            got = held[quantity]
            if got is None or abs(Decimal(str(got)) - value) >= step / 2:
                now = (
                    "couldn't be read back" if got is None else f"read back as {got:g}"
                )
                raise ToolError(
                    f"{output}'s {quantity} {now} after {value} was sent.",
                    unit=self.unit.name,
                    next_step=f"Check {self.unit.name}_status before you use {output}.",
                )
        return ConfigureResult(
            output=output, volts=volts, amps=amps, notes=[*found, *notes]
        )

    def _target(
        self, output: str, quantity: Quantity, value: float, notes: list[str]
    ) -> tuple[Decimal, Decimal]:
        """What to send for ``value`` and its step. The limit holds for both, so that
        rounding never brings a value under it."""
        limit, step = (
            self.ceilings(output),
            getattr(self.rated(output), f"{quantity}_step"),
        )
        asked, most = Decimal(str(value)), Decimal(str(getattr(limit, quantity)))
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
        return target, step

    def _require_off(self, ctx: SequenceContext, output: str) -> None:
        live = self.read_output(ctx, output)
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
        notes = []
        with self.write_sequence(ctx, turning_off=True):
            self._record(ctx, {})
            self.send_off(ctx, named)
            readings = self._read_outputs(ctx)
            if left := [output for output in named if readings[output] != "off"]:
                # One output can hold another on.
                self._record(ctx, {})
                self.send_off(ctx, everything)
                readings = self._read_outputs(ctx)
                others = [output for output in everything if output not in named]
                notes.append(
                    f"{listed(left)} didn't read off after its OFF, so every output got"
                    f" another{f', {listed(others)} too' if others else ''}."
                )
        if all(live == "off" for live in readings.values()):
            ctx.unit.off_verified = True
        if self._in_remote() in ctx.unit.notices:
            notes.append(self._in_remote())
        return SafeReport(
            unit=self.unit.name,
            outputs=readings,
            details={
                output: f"{live}, read after the turn-off"
                if live != "unknown"
                else "unknown: it didn't read on or off after the turn-off"
                for output, live in readings.items()
            },
            cannot_switch=list(self.fixed_outputs().values()),
            notes=notes,
        )

    def make_safe(self, ctx: SequenceContext) -> SafeReport:
        return self._turn_off(ctx, list(self.unit.limits))

    def emergency_off(self, ctx: SequenceContext) -> SafeReport:
        """The worker has opened the link again and asked who it is by then."""
        return self.make_safe(ctx)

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
