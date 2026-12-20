"""Generator policies and sequences. Families translate settings and replies."""

import inspect
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractContextManager, nullcontext
from decimal import Decimal
from typing import ClassVar

from beamfind.arming import LevelRange
from beamfind.catalog.scpi import ParsedCommand
from beamfind.config import ConfigError, UnitConfig
from beamfind.effects import Effect
from beamfind.generator.hooks import GeneratorHooks, WaveformHooks
from beamfind.generator.levels import (
    GENERATOR_LIMITS,
    GeneratorModelRow,
    Levels,
    Setting,
    SignedLimits,
    checked_text_problem,
    contains,
    format_change,
    format_range,
    load_text,
    moved_settings,
    peaks,
    requested_peaks,
    resolve_limits,
)
from beamfind.generator.limit_changes import (
    FailedRaise,
    prepare_limits,
    yield_to_turn_off,
)
from beamfind.generator.timer import TimerBook
from beamfind.generator.types import (
    ArbLoadArgs,
    ArbLoadResult,
    ArbSaveArgs,
    ArbSaveResult,
    ChannelStatus,
    ConfigureArgs,
    ConfigureResult,
    GeneratorStatus,
    InstrumentError,
    LimitsResult,
    LimitTables,
    LowerArgs,
    OutputOffArgs,
    RaiseArgs,
    StatusArgs,
)
from beamfind.instruments.base import (
    IDN_ENTRY,
    CallContext,
    Driver,
    Identity,
    OutputState,
    SafeReport,
    ToolError,
    ToolInput,
    ToolResult,
    equipment_class,
    tool,
    tool_effects,
)
from beamfind.limits import ChannelPolicy, LimitsError, classify
from beamfind.transports.base import AmbiguousIO, DeviceGone
from beamfind.workers import Cancelled, Health, Priority, SequenceContext, UnitState

# What a turn-off that didn't read off says (the 2230's wording).
STILL_OFF = "bench_safe still turns the outputs off"
# A link clear, the identity check, every OFF and every read, with room to spare.
TURN_OFF_S = 30.0
# The last of a grant's notes: what bounds an armed output's time on, and what its
# turn-off depends on (the owner's short wording).
GRANT_TIMER_NOTE = (
    "each armed turn-on's timer is due by the grant's end; turning off needs"
    " Beamfind running, awake and connected"
)


def _listed(names: Iterable[str]) -> str:
    names = list(names)
    if len(names) < 2:
        return "".join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"


def _described(error: BaseException) -> str:
    return f"{type(error).__name__}: {error}" if str(error) else type(error).__name__


@equipment_class
class GeneratorDriver(GeneratorHooks, Driver):
    """A family owns its instrument operations. All generators share these gates."""

    models: ClassVar[tuple[GeneratorModelRow, ...]]
    instrument_label = "generator"
    output_bearing = True
    quarantine_exit = "safe"
    limits_model = GENERATOR_LIMITS
    timer: TimerBook | None = None
    # The connection whose error queue was drained since the link's last clear.
    _quiet_generation: int | None = None
    # A direct identity query's call, with the readings from before it.
    _held: tuple[SequenceContext, object, float | None] | None = None

    @classmethod
    def check_class(cls) -> None:
        if hasattr(GeneratorDriver, "model"):
            raise TypeError("only a family may declare a generator model")
        if not cls.output_bearing or cls.quarantine_exit != "safe":
            raise TypeError(
                "a generator has outputs and leaves quarantine through bench_safe"
            )
        if cls.limits_model is not GENERATOR_LIMITS:
            raise TypeError("generators share the signed limits_model")
        if not all(isinstance(row, GeneratorModelRow) for row in cls.models):
            raise TypeError("models must contain GeneratorModelRow entries")
        for name in ("check_parsed", "check_wire", "live_predicates", "check_limits"):
            if inspect.getattr_static(cls, name) is vars(Driver)[name]:
                raise TypeError(f"the family must implement {name} for direct commands")
        hooks = WaveformHooks if issubclass(cls, WaveformHooks) else GeneratorHooks
        for name in hooks.__abstractmethods__:
            method = inspect.getattr_static(cls, name)
            if (
                not inspect.isfunction(method)
                or getattr(method, "__isabstractmethod__", False)
                or inspect.iscoroutinefunction(method)
                or inspect.isgeneratorfunction(method)
                or inspect.isasyncgenfunction(method)
            ):
                raise TypeError(
                    f"{cls.__name__} must implement {name} as a synchronous method"
                )
            count = len(inspect.signature(getattr(hooks, name)).parameters)
            try:
                inspect.signature(method).bind(*([None] * count))
            except TypeError as e:
                raise TypeError(f"{cls.__name__}.{name} has the wrong signature") from e
        for name, method in vars(GeneratorDriver).items():
            if (
                inspect.isfunction(method)
                and inspect.getattr_static(cls, name) is not method
            ):
                raise TypeError(f"{name} belongs to the generator class")
        if tool_effects(cls) != tool_effects(GeneratorDriver):
            raise TypeError("the generator class declares all generator tools")

    # The layout is known from the bench file even before identification.
    def _configured_row(self, unit: UnitConfig) -> GeneratorModelRow:
        rows = [r for r in self.models if set(r.channels) == unit.limits.keys()]
        if not rows:
            wanted = " or ".join(", ".join(r.channels) for r in self.models)
            given = ", ".join(unit.limits) or "no channels"
            raise ConfigError(
                f"unit {unit.name} needs limits for {wanted}, got {given}"
            )
        return rows[0]

    def validate_unit(self, unit: UnitConfig) -> None:
        row = self._configured_row(unit)
        for channel in row.channels:
            try:
                resolve_limits(row, self._read_policy(unit, channel))
            except LimitsError as e:
                raise ConfigError(f"units.{unit.name}.limits.{channel} — {e}") from None

    def row_problem(self, row: GeneratorModelRow) -> str | None:
        if row != self._configured_row(self.unit):
            return "this model does not match the configured generator channels"
        return None

    def check_policy(self, channel: str, policy: ChannelPolicy) -> str | None:
        row = self._configured_row(self.unit)
        if channel not in row.channels:
            return f"{self.unit.name} has no channel {channel}"
        try:
            resolve_limits(row, policy)
        except LimitsError as e:
            return str(e)
        return None

    def signed_limits(self, channel: str) -> SignedLimits:
        return resolve_limits(self._configured_row(self.unit), self.policy(channel))

    def limit_notices(
        self, *, policies: Mapping[str, ChannelPolicy] | None = None
    ) -> list[str]:
        row = self._configured_row(self.unit)
        notices = []
        for channel in row.channels:
            bounds = (
                self.signed_limits(channel)
                if policies is None
                else resolve_limits(row, policies[channel])
            )
            if bounds.none:
                notices.append(
                    format_range(
                        row, channel, bounds.limits, bounds.load, none=bounds.none
                    )
                )
        return notices

    def resolve(self, channel: str, policy: ChannelPolicy) -> LevelRange:
        """The signed limits ``policy`` sets on ``channel`` at its declared load, a
        "none" the rated window quantized inward, so the shared gates, which
        compare exactly, accept a range copied from the shown limits."""
        row = self._configured_row(self.unit)
        if channel not in row.channels:
            raise LimitsError(f"{self.unit.name} has no channel {channel}")
        bounds = resolve_limits(row, policy).limits
        return LevelRange(high=bounds.high, low=bounds.low)

    def limit_lines(
        self,
        *,
        policies: Mapping[str, ChannelPolicy] | None = None,
        ranges: Mapping[str, LevelRange] | None = None,
    ) -> list[str]:
        """Every signed range a person sees, through the one formatter, in the
        model's channel order: the limits in force; candidate ``policies``, each at
        its own load (LimitsError for one that doesn't resolve); or a grant's
        ``ranges`` at the declared load in force."""
        if policies is not None and ranges is not None:
            raise TypeError("give candidate policies or a grant's ranges, not both")
        row = self._configured_row(self.unit)
        lines = []
        for channel in row.channels:
            if ranges is not None:
                if channel in ranges:
                    bounds = Levels(ranges[channel].low, ranges[channel].high)
                    load = self.policy(channel)["load"]
                    lines.append(format_range(row, channel, bounds, load))
                continue
            if policies is None:
                signed = self.signed_limits(channel)
            elif channel in policies:
                signed = resolve_limits(row, policies[channel])
            else:
                continue
            lines.append(
                format_range(row, channel, signed.limits, signed.load, none=signed.none)
            )
        return lines

    def grant_notes(self, ranges: Mapping[str, LevelRange]) -> list[str]:
        """What a grant on this generator must show, word for word, since its armed
        calls are never prompted: each range at the declared load, each output that
        is always live, and who turns an armed output off."""
        unit = self.unit.name
        return [
            *(f"{unit} {line}" for line in self.limit_lines(ranges=ranges)),
            *(f"{unit}: {line}" for line in self.always_live()),
            f"{unit}: {GRANT_TIMER_NOTE}",
        ]

    def on_connect(self, ctx: SequenceContext) -> None:
        # The worker has already confirmed the identity on this connection.
        locked = self.panel_locked(ctx)
        if locked:
            self.release_panel(ctx)
            locked = self.panel_locked(ctx)
            if locked is False:
                ctx.unit.connection_notes.append("Beamfind released the panel lock.")
        power = self.power_on(ctx)
        if power is None:
            ctx.unit.connection_notes.append("The power-on setting could not be read.")
        for error in self._errors(ctx):
            ctx.unit.connection_notes.append(error.text)
        if locked is not False:
            raise ToolError(
                "The panel lock did not read unlocked.", next_step=self.panel_stop()
            )

    def begin_write(
        self, ctx: SequenceContext, *, turning_off: bool = False
    ) -> list[str]:
        self.enter_write(ctx, turning_off)
        return [] if turning_off else self.collect_errors(ctx)

    def end_write(self, ctx: SequenceContext) -> None:
        self.leave_write(ctx)
        # The error queue is read here, within the sequence, rather than by
        # the worker after it: a link lost here never leaves a result's off
        # reading beside the unknown its recovery records.
        for text in self._final_errors(ctx):
            ctx.note(text)
        ctx.skip_error_collection()

    def _final_errors(self, ctx: SequenceContext) -> list[str]:
        """Drain the error queue at a sequence's end. A link lost here leaves
        every output unknown; a reply that only fails to decode leaves the
        link and the readings standing."""
        try:
            return [e.text for e in self._errors(ctx)]
        except Exception as e:
            transport = ctx.transport
            lost = isinstance(e, (AmbiguousIO, DeviceGone))
            if lost or transport is None or transport.poisoned:
                self._record(ctx, {}, whole=True)
                raise
            ctx.note(f"the error queue couldn't be read at the end: {e}")
            return []
        except BaseException:
            self._record(ctx, {}, whole=True)
            raise

    def collect_errors(self, ctx: SequenceContext) -> list[str]:
        return [e.text for e in self._errors(ctx)]

    def _channel(
        self, ctx: SequenceContext, channel: str, *, output: OutputState | None = None
    ) -> ChannelStatus:
        row = self._configured_row(self.unit)
        bounds = self.signed_limits(channel)
        settings = self.read_settings(ctx, channel)
        limits = self.read_limits(ctx, channel)
        if output is None:
            output = self.output_now(ctx, channel)
        signal = peaks(row, settings, bounds.load, instrument_limits=limits)
        return ChannelStatus(
            output=output,
            timer=self.timer.view(channel) if self.timer else None,
            output_reason="The output state could not be read."
            if output == "unknown"
            else None,
            settings=settings,
            external_inputs=self.external_inputs(settings),
            declared_load=bounds.load,
            nominal_peaks=peaks(row, settings, bounds.load, readback=False)
            if signal
            else None,
            peaks=signal,
            peaks_reason=None
            if signal
            else "Need a known shape and consistent load, Vpp levels and instrument limits.",
            limits=format_range(
                row, channel, bounds.limits, bounds.load, none=bounds.none
            ),
            instrument_limits={**limits, "notice": "not managed by Beamfind"},
        )

    def direct_snapshot(self, ctx: SequenceContext, parsed: ParsedCommand) -> dict:
        return {
            "channels": {
                ch: self._channel(ctx, ch).model_dump(mode="json")
                for ch in self.unit.limits
            }
        }

    def _complete_policies(self, tables: LimitTables) -> LimitTables:
        if tables.keys() != self.unit.limits.keys():
            raise ToolError(
                f"Give high, low and load for exactly {', '.join(self.unit.limits)}."
            )
        try:
            return {
                ch: dict(self.limits_model.parse_complete(ch, table))
                for ch, table in tables.items()
            }
        except LimitsError as e:
            raise ToolError(str(e)) from e

    def _proposed_change(self, after: LimitTables) -> str:
        before = {ch: self.policy(ch) for ch in self.unit.limits}
        proposed = self._complete_policies(after)
        try:
            if classify(self.limits_model, before, proposed) != "raise":
                raise ToolError("The proposed limits do not raise anything.")
            return format_change(
                self._configured_row(self.unit), self.unit.name, before, proposed
            )
        except LimitsError as e:
            raise ToolError(str(e)) from e

    def _status(
        self, ctx: SequenceContext, after: LimitTables | None = None
    ) -> GeneratorStatus:
        identity = ctx.unit.identity
        assert identity is not None
        change = self._proposed_change(after) if after is not None else None
        channels = {ch: self._channel(ctx, ch) for ch in self.unit.limits}
        notices = [*ctx.unit.notices, *self.limit_notices()]
        if (
            after is not None
            and any(after[ch]["load"] != s.declared_load for ch, s in channels.items())
            and any(s.output != "off" for s in channels.values())
        ):
            unit = self.unit.name
            notices.append(
                f"{unit}_limits_raise will refuse this load change until every output "
                f"reads off. Use {unit}_output_off first."
            )
        if ctx.frozen_notice:
            notices.append(ctx.frozen_notice)
        result = GeneratorStatus(
            change=change,
            model=identity.row.idn_model,
            firmware=identity.firmware,
            serial=identity.serial,
            row=identity.row,
            notices=notices,
            channels=channels,
            panel_locked=self.panel_locked(ctx),
            power_on=self.power_on(ctx),
            fixed_outputs=self.fixed_outputs(),
            errors=self.collect_errors(ctx),
        )
        ctx.skip_error_collection()
        return result

    @tool(name="status", title="Generator status", effect=Effect.PASSIVE)
    async def status(self, call: CallContext, args: StatusArgs) -> GeneratorStatus:
        """Read the generator's settings, its output and its timer.
        Null readings are unknown. Peaks bound settled levels at the declared load,
        including readback rounding. Nominal peaks use the displayed values.
        The display load and the instrument's own limits are reported as read.
        To preview a limits raise, give after with high, low and load for every
        channel. Copy the returned change line exactly into the raise."""
        unit = self.unit.name
        try:
            return await call.app.workers[unit].submit(
                lambda ctx: self._status(ctx, args.after),
                label=f"{unit}_status",
                authority=call.authority,
                writes=False,
                deadline_s=30,
            )
        except OSError as error:
            raise self._link_error(error, "the status check") from error

    def require_off(self, channel: str, output: OutputState) -> None:
        if output == "off":
            return
        unit = self.unit.name
        way = f"{unit}_set_live" if output == "on" else f"{unit}_status"
        raise ToolError(
            f"{channel} is {output}. Use {way}.",
            unit=unit,
            next_step=f"Use {unit}_configure for signal settings while off.",
        )

    def prepare_off(
        self,
        ctx: SequenceContext,
        channel: str,
        current: ChannelStatus,
        changes: dict[str, Setting],
    ) -> ChannelStatus:
        """A known non-Vpp display can be corrected and read again.
        Missing evidence cannot justify a change to the signal.
        """
        self.require_off(channel, current.output)
        settings = current.settings
        if current.peaks is None and (
            settings["unit"] in (None, "Vpp")
            or any(
                settings[key] is None
                for key in ("load", "shape", "amplitude", "offset")
            )
        ):
            raise ToolError(
                f"The signal peaks are unknown. Check {self.unit.name}_status."
            )
        for mode in current.external_inputs:
            if (
                changes.get(mode) is True
                and changes.get(f"{mode}_source") != "internal"
            ):
                self.require_internal(current, mode)
        return self.display_basis(ctx, channel, current)

    def require_internal(self, current: ChannelStatus, mode: str) -> None:
        """An enable can use a source previously selected at the panel."""
        if (
            mode in current.external_inputs
            and current.external_inputs[mode] is not False
        ):
            raise ToolError(
                f"The {mode} source is external or unknown. Select an internal source first."
            )

    def _check_errors(
        self, ctx: SequenceContext, errors: list[InstrumentError] | None = None
    ) -> None:
        if errors is None:
            errors = self.read_errors(ctx, False)
        if errors:
            reason = (
                "The generator refused the setting."
                if errors[0].kind == "refusal"
                else "The generator reported a fault."
            )
            raise ToolError(
                reason,
                unit=self.unit.name,
                errors=[e.text for e in errors],
                next_step=f"Check {self.unit.name}_status before making further changes.",
            )

    def display_basis(
        self, ctx: SequenceContext, channel: str, current: ChannelStatus
    ) -> ChannelStatus:
        """Only these two changes are safe without an output reading."""
        load = current.declared_load
        change_load = current.settings["load"] != load
        change_unit = current.settings["unit"] != "Vpp"
        if change_load:
            ctx.check_cancelled()
            self._forget(ctx, channel)
            self.set_load(ctx, channel, load)
            self._check_errors(ctx)
        if change_unit:
            ctx.check_cancelled()
            self._forget(ctx, channel)
            self.set_vpp(ctx, channel)
            self._check_errors(ctx)
        if change_load or change_unit:
            current = self._channel(ctx, channel)
            self.require_basis(current)
            ctx.note(f"{channel} display now reads {load_text(load)} and Vpp.")
        return current

    def require_basis(self, current: ChannelStatus) -> None:
        if (
            current.settings["load"] != current.declared_load
            or current.settings["unit"] != "Vpp"
        ):
            raise ToolError(
                "The declared load and Vpp did not read back. The peaks are unknown.",
                next_step=f"Check {self.unit.name}_status.",
            )
        if current.peaks is None:
            raise ToolError(
                f"The signal peaks are unknown. Check {self.unit.name}_status."
            )

    def _off_order(
        self, changes: dict[str, Setting], current: ChannelStatus
    ) -> list[str]:
        """Keep room for the swing even when the first change is below a step."""
        order = self.setting_order(changes, current.settings)
        old = current.settings["offset"]
        if {"high", "low"} <= changes.keys():
            if current.settings["high"] is None:
                raise ToolError(f"Could not read high. Check {self.unit.name}_status.")
            # Move the end in the direction of travel first. This leaves
            # the wider intermediate swing, even at the minimum amplitude.
            total = Decimal(str(changes["high"])) + Decimal(str(changes["low"]))
            if total < 2 * Decimal(str(old)):
                order.remove("low")
                order.insert(order.index("high"), "low")
        if {"amplitude", "offset"} <= changes.keys():
            requested, present = changes["amplitude"], current.settings["amplitude"]
            offset_first = requested > present
            row = self._configured_row(self.unit)
            errors = row.readback_errors(current.settings)
            if (
                errors
                and abs(Decimal(str(requested)) - Decimal(str(present))) <= errors[0]
            ):
                # The display may hide which swing is wider. Choose the
                # offset with more room inside the instrument's own limits.
                low = current.instrument_limits.get("low")
                high = current.instrument_limits.get("high")
                if low is not None and high is not None and low < high:
                    center = (low + high) / 2
                    offset_first = abs(changes["offset"] - center) < abs(old - center)
            if offset_first:
                order.remove("offset")
                order.insert(order.index("amplitude"), "offset")
        return order

    def _configure(
        self, ctx: SequenceContext, channel: str, changes: dict[str, Setting]
    ) -> ConfigureResult:
        row = self._configured_row(self.unit)
        with ctx.report_writes_on_error(), self.write_sequence(ctx) as found:
            before = self._channel(ctx, channel)
            if changes:
                current = self.prepare_off(ctx, channel, before, changes)
            else:
                current = self.display_basis(ctx, channel, before)
            initial = current.settings
            # A display repair can change how levels read. Report unrelated
            # changes too, even when the caller requested no signal writes.
            moved = moved_settings(row, before.settings, current.settings) - {
                "load",
                "unit",
            }
            side_effects = moved & {"amplitude", "offset", "high", "low"}
            unexpected = moved - side_effects
            order = self._off_order(changes, current)
            # The display can hide which end goes first at the smallest swing.
            # Either order keeps every step between the old and new ends, so
            # one the generator refused, changing nothing, is tried the other way.
            swappable = {"high", "low"} <= changes.keys()
            index = 0
            while index < len(order):
                name = order[index]
                index += 1
                value = changes[name]
                self.require_off(channel, current.output)
                self.require_basis(current)
                if value is True:
                    self.require_internal(current, name)
                ctx.check_cancelled()
                previous = current.settings
                self._forget(ctx, channel)
                expected = self.write_setting(ctx, channel, name, value, previous)
                errors = self.read_errors(ctx, False)
                other = {"high": "low", "low": "high"}.get(name)
                # Only the first of the pair, before the other has gone out.
                if (
                    swappable
                    and other is not None
                    and order.index(other) >= index
                    and errors
                    and all(e.kind == "refusal" for e in errors)
                ):
                    swappable = False
                    current = self._channel(ctx, channel)
                    if not moved_settings(row, previous, current.settings):
                        order.remove(other)
                        order.insert(index - 1, other)
                        index -= 1
                        continue
                self._check_errors(ctx, errors)
                current = self._channel(ctx, channel)
                moved = moved_settings(row, previous, current.settings) - {name}
                side_effects.update(moved & expected)
                unexpected.update(moved - expected)
                if current.settings[name] is None:
                    raise ToolError(
                        f"{name} could not be read back. Check {self.unit.name}_status."
                    )
                if not self.setting_matches(name, value, current.settings):
                    raise ToolError(
                        f"{name} did not read back as requested. Sent {value!r}, "
                        f"read {current.settings[name]!r}. Check {self.unit.name}_status."
                    )
            notes = list(found)
            # Check both the readback and the values verified in this call.
            # The latter can have more digits than the display retains.
            limits = self.signed_limits(channel).limits
            inside = current.within(row, limits)
            if inside and changes.keys() & {"amplitude", "offset", "high", "low"}:
                sent = requested_peaks(row, initial, changes, current.declared_load)
                inside = contains(row, limits, sent, resolved=True)
            if not inside:
                why = (
                    "unknown" if current.peaks is None else f"outside {current.limits}"
                )
                notes.append(
                    f"The peaks at the generator's resolution are {why}. "
                    f"{self.unit.name}_output_on would refuse."
                )
            return ConfigureResult(
                channel=channel,
                before=before,
                after=current,
                side_effects=sorted(side_effects),
                unexpected=sorted(unexpected),
                notes=notes,
            )

    @tool(name="configure", title="Configure the generator", effect=Effect.CONFIGURE)
    async def configure(
        self, call: CallContext, args: ConfigureArgs
    ) -> ConfigureResult:
        """Change the generator's signal settings.
        With the output off, give frequencies in Hz, times in seconds, phase in
        radians, levels in volts and amplitude in Vpp. Modulation must be internal.
        An empty change restores the declared load and Vpp display, even while on.
        Check the readback for changes to other settings."""
        channel = args.channel
        if channel is None and len(self.unit.limits) == 1:
            channel = next(iter(self.unit.limits))
        if channel not in self.unit.limits:
            raise ToolError(f"Choose a channel from {', '.join(self.unit.limits)}.")
        changes = args.model_dump(exclude={"channel"}, exclude_none=True)
        unit = self.unit.name
        for name, value in changes.items():
            changes[name] = self.check_setting(call.app.catalogs[unit], name, value)
        try:
            return await call.app.workers[unit].submit(
                lambda ctx: self._configure(ctx, channel, changes),
                label=f"{unit}_configure",
                authority=call.authority,
                writes=True,
                deadline_s=30 + 2 * len(changes),
            )
        except OSError as error:
            raise self._link_error(error, "configuration") from error

    # Turning off and verified off. Off is only ever an output read off. What
    # wasn't read is unknown, also after a reconnect: the worker drops the
    # snapshot on every new connection.

    def _record(
        self,
        ctx: SequenceContext,
        readings: Mapping[str, OutputState],
        *,
        whole: bool = False,
    ) -> None:
        """Store fresh output readings as the unit's snapshot. With ``whole``,
        every channel not in ``readings`` becomes unknown; otherwise it keeps
        its last reading on this connection. The snapshot and ``turned_on_by``
        are replaced, never changed, so a reader on another thread never sees
        one change."""
        old = ctx.unit.snapshot if isinstance(ctx.unit.snapshot, dict) else {}
        kept = {} if whole else dict(old.get("channels") or {})
        channels = {}
        owners = dict(ctx.unit.turned_on_by)
        for ch in self.unit.limits:
            live = readings.get(ch, kept.get(ch, {}).get("live", "unknown"))
            pending = self.timer.pending_op(ch) if self.timer else None
            channels[ch] = {
                "live": live,
                "timer_on": pending is not None if self.timer else None,
            }
            if live == "off":
                owners.pop(ch, None)
            elif live == "on" and pending is not None:
                # A reconnect drops ownership, but the timer follows the instrument.
                owners[ch] = pending
        observed = self.timer.wall() if self.timer else time.time()
        ctx.unit.snapshot = {"observed_at": observed, "channels": channels}
        ctx.unit.snapshot_at = observed
        ctx.unit.turned_on_by = owners
        if readings and all(c["live"] == "off" for c in channels.values()):
            self._withdraw_panel_notice(ctx)

    def refresh_timers(self, state: UnitState) -> None:
        """A commit or verified OFF can change a timer after the last reading.
        Keep that reading and its time, including an unknown after a fault."""
        snapshot = state.snapshot
        if self.timer is None or snapshot is None:
            return
        channels = {
            ch: {**entry, "timer_on": self.timer.pending_op(ch) is not None}
            for ch, entry in snapshot["channels"].items()
        }
        state.snapshot = {**snapshot, "channels": channels}

    def _read_outputs(self, ctx: SequenceContext) -> dict[str, OutputState]:
        """Read every output afresh. Whatever happens, store what was read and
        leave the rest unknown."""
        readings: dict[str, OutputState] = {}
        try:
            for ch in self.unit.limits:
                readings[ch] = self.output_now(ctx, ch)
        finally:
            self._record(ctx, readings, whole=True)
        return readings

    def output_now(self, ctx: SequenceContext, channel: str) -> OutputState:
        """Read the channel's output. ``observe_reply`` stores the reading; a
        read that fails leaves the output unknown."""
        try:
            return self.read_output(ctx, channel)
        except BaseException:
            self._forget(ctx, channel)
            raise

    def _forget(self, ctx: SequenceContext, channel: str) -> None:
        """Before a write to the channel: unknown until read again."""
        self._record(ctx, {channel: "unknown"})

    def observe_reply(self, ctx: SequenceContext, entry_id: str, reply: str) -> None:
        if entry_id == IDN_ENTRY:
            # The worker accepted this identity, so the connection is the one
            # read before this call's identity query, and its readings stand.
            held, self._held = self._held, None
            if held is not None and held[0] is ctx:
                ctx.unit.snapshot, ctx.unit.snapshot_at = held[1], held[2]
            return
        # Every output reading, the class's own and direct ones, is the latest.
        channel = self.output_entry(entry_id)
        if channel in self.unit.limits:
            self._record(ctx, {channel: self.output_state(reply)})

    def before_query(self, ctx: SequenceContext, parsed: ParsedCommand) -> None:
        # A direct reading replaces the output's, even if it fails; an identity
        # check that fails leaves the connection unidentified.
        if parsed.entry.id == IDN_ENTRY:
            self._held = (ctx, ctx.unit.snapshot, ctx.unit.snapshot_at)
            self._record(ctx, {}, whole=True)
        elif (channel := self.output_entry(parsed.entry.id)) in self.unit.limits:
            self._forget(ctx, channel)

    def before_direct(self, ctx: SequenceContext, parsed: ParsedCommand) -> None:
        self._record(ctx, {}, whole=True)

    def identify(self, ctx: SequenceContext) -> Identity:
        # Until this identity is accepted, nothing read before it stands.
        self._held = None
        self._record(ctx, {}, whole=True)
        identity = super().identify(ctx)
        # It answered on a link that opened or cleared: the panel isn't needed.
        self._withdraw_panel_notice(ctx)
        return identity

    def snapshot(self, ctx: SequenceContext) -> dict:
        self._read_outputs(ctx)
        return ctx.unit.snapshot

    def outputs_not_off(self, ctx: SequenceContext) -> list[str]:
        readings = self._read_outputs(ctx)
        return [
            f"{ch} reads {live}" + ("" if live == "on" else " (not read off)")
            for ch, live in readings.items()
            if live != "off"
        ]

    def busy_reasons(self, state: UnitState) -> list[str]:
        unit = self.unit.name
        snapshot = state.snapshot if isinstance(state.snapshot, dict) else {}
        channels = snapshot.get("channels") or {}
        reasons = super().busy_reasons(state)
        for ch in self.unit.limits:
            entry = channels.get(ch)
            live = entry.get("live") if isinstance(entry, dict) else None
            if live == "on":
                reasons.append(
                    f"{unit} {ch} last read on: {unit}_status reads it again,"
                    f" and {unit}_output_off turns it off"
                )
            elif live != "off":
                reasons.append(
                    f"{unit} {ch} last read unknown: {unit}_status reads it again"
                )
        if self.timer is not None:
            reasons.extend(self.timer.busy_reasons())
        return reasons

    def _panel_notice(self, channels: Iterable[str]) -> str:
        channels = list(channels)
        stay = "stays" if len(channels) == 1 else "stay"
        return (
            f"Beamfind can't reach {self.unit.name} to send or verify a turn-off."
            f" {_listed(channels)} {stay} unknown until read. {self.panel_stop()}"
        )

    def on_link_failure(self, ctx: SequenceContext) -> None:
        """The worker couldn't establish or recover the connection."""
        self._record(ctx, {}, whole=True)
        ctx.unit.off_verified = False
        self._stand_panel_notice(ctx)
        ctx.note(self._panel_notice(self.unit.limits))

    def _stand_panel_notice(self, ctx: SequenceContext) -> None:
        text = self._panel_notice(self.unit.limits)
        ctx.edit_notices(
            lambda notices: notices if text in notices else [*notices, text]
        )

    def _withdraw_panel_notice(self, ctx: SequenceContext) -> None:
        text = self._panel_notice(self.unit.limits)
        if text in ctx.unit.notices:
            ctx.edit_notices(lambda notices: [n for n in notices if n != text])

    def _errors(self, ctx: SequenceContext) -> list[InstrumentError]:
        """Drain the error queue. The first drain on a connection, and the
        first after a link clear, expects the one interruption a clear may
        leave (the family's ``read_errors`` decides what that is)."""
        expected = self._quiet_generation != ctx.unit.generation
        errors = self.read_errors(ctx, expected)
        self._quiet_generation = ctx.unit.generation
        return errors

    def _clear_link(self, ctx: SequenceContext) -> None:
        """The family's transport clear. Only a clear that ends in step unpoisons
        the link; one that fails raises, and nothing more is sent."""
        try:
            ctx.clear()
        finally:
            self._quiet_generation = None
        # Cleared, the link no longer needs the panel, whatever the outputs read.
        self._withdraw_panel_notice(ctx)

    def recover(self, ctx: SequenceContext, error: AmbiguousIO) -> Health:
        """Clear the link, identify, then read every output afresh. Until read,
        each is unknown. A link that can't be cleared quarantines the unit, and
        a standing notice names the panel way."""
        self._record(ctx, {}, whole=True)
        try:
            self._clear_link(ctx)
        except DeviceGone:
            raise
        except Exception as e:  # noqa: BLE001 - a failed clear quarantines
            ctx.note(f"recovery couldn't clear the link: {_described(e)}")
            return Health.QUARANTINED
        unidentified = ctx.unit.identity is None
        try:
            self.identify(ctx)
            self._read_outputs(ctx)
        except DeviceGone:
            raise
        except Exception as e:  # noqa: BLE001 - a failed recovery quarantines
            ctx.note(f"recovery failed after the link clear: {_described(e)}")
            return Health.QUARANTINED
        if unidentified:
            # The fault met the worker's own identity check. Recovery's *IDN?
            # is accepted, but the worker then closes this connection, and a
            # reading taken here would outlive it: leave every output unknown.
            self._record(ctx, {}, whole=True)
        return Health.OK

    def _turn_off(
        self,
        ctx: SequenceContext,
        channels: list[str],
        *,
        emergency: bool,
        sending: Callable[[], AbstractContextManager] = nullcontext,
        timer_item: bool = False,
    ) -> SafeReport:
        """Every Beamfind turn-off. A poisoned link is cleared first, and on
        the emergency route the identity is checked before any write. Then
        OFF goes to each channel, and every output is read afresh. Once this
        sequence runs, no lease, drain, quarantine or reading stops it, though
        output_off is still refused at admission as any ordinary call is; only
        bench_safe goes past that. Nothing here waits on the disk before an
        OFF."""
        unit = self.unit.name
        transport = ctx.transport
        if transport is None:
            raise ToolError("the transport isn't open", unit=unit)
        if transport.poisoned:
            try:
                self._clear_link(ctx)
            except DeviceGone:
                raise
            except Exception as e:
                self._record(ctx, {}, whole=True)
                self._stand_panel_notice(ctx)
                stop = self._panel_notice(channels)
                raise ToolError(
                    f"{unit}'s link couldn't be cleared: {_described(e)}",
                    unit=unit,
                    errors=[stop],
                    next_step=self.panel_stop(),
                ) from e
            ctx.note(f"{ctx.unit.busy or 'the turn-off'} cleared the link first")
        if emergency:
            self.identify(ctx)
        # The timer item takes its own marks and writes one record after all
        # due channels. Other callers own the marks for this sequence.
        book = None if timer_item else self.timer
        marks = {}
        verified = False
        readings: dict[str, OutputState] = {}
        read = lost = False
        try:
            with self.write_sequence(ctx, turning_off=True) as found:
                self._record(ctx, dict.fromkeys(channels, "unknown"))
                for ch in channels:
                    if book is not None:
                        marks[ch] = book.before_off(ch)
                    with sending():
                        self.send_off(ctx, ch)
                try:
                    for ch in self.unit.limits:
                        readings[ch] = self.output_now(ctx, ch)
                        if book is not None and ch in marks and readings[ch] == "off":
                            book.verified_off(ch, marks[ch])
                            verified = True
                finally:
                    self._record(ctx, readings, whole=True)
                read = True
                # end_write reads the error queue next. A link lost there
                # leaves every output unknown.
        except Exception as error:
            # The timer's item keeps the reading it saw after its OFF: the
            # fault came after it, and recovery follows this item.
            if not (timer_item and read):
                raise
            ctx.note(f"the link failed after the turn-off read: {_described(error)}")
            lost = True
        finally:
            # A later read or cleanup can lose the link. The verified end
            # still stands, even though the current output is now unknown.
            if verified and book is not None and (problem := book.write_end_record()):
                ctx.note(problem)
        if not lost and readings and all(v == "off" for v in readings.values()):
            ctx.unit.off_verified = True
        return SafeReport(
            unit=unit,
            outputs=readings,
            details={
                ch: (
                    f"{live}, read after the turn-off"
                    if live != "unknown"
                    else "unknown: the output couldn't be read after the turn-off"
                )
                for ch, live in readings.items()
            },
            cannot_switch=list(self.fixed_outputs().values()),
            errors=found,
        )

    def turn_off_channel(
        self,
        ctx: SequenceContext,
        channel: str,
        *,
        emergency: bool,
        sending: Callable[[], AbstractContextManager] = nullcontext,
    ) -> OutputState:
        """The service timer's turn-off of its own channel (its ChannelTurnOff),
        with ``emergency=ctx.identity_delegated``. ``sending`` wraps the OFF
        alone. It only sends and reads: the timer's item takes the marks, ends
        the obligations and writes the end record itself. Every output read
        off sets ``off_verified``, as bench_safe's turn-off does. Returns the
        channel's reading after the OFF."""
        report = self._turn_off(
            ctx, [channel], emergency=emergency, sending=sending, timer_item=True
        )
        return report.outputs.get(channel, "unknown")

    def make_safe(self, ctx: SequenceContext) -> SafeReport:
        return self._turn_off(ctx, list(self.unit.limits), emergency=False)

    def emergency_off(self, ctx: SequenceContext) -> SafeReport:
        """On a quarantined or wedged unit: clear a poisoned link, check the
        identity, then turn every output off and read it. No on_connect."""
        return self._turn_off(ctx, list(self.unit.limits), emergency=True)

    def _named(self, names: list[str] | None) -> tuple[list[str], list[str]]:
        """The model's channels a turn-off names, in any case, and the names it
        lacks. None or no names mean every channel."""
        if not names:
            return list(self.unit.limits), []
        known = {ch.casefold(): ch for ch in self.unit.limits}
        keys = [(n, n.strip().casefold()) for n in names]
        named = [known[key] for _, key in keys if key in known]
        lacking = [n for n, key in keys if key not in known]
        return list(dict.fromkeys(named)), list(dict.fromkeys(lacking))

    @tool(
        name="output_off",
        title="Turn the generator off",
        effect=Effect.CONFIGURE,
        on_invalid=lambda _: STILL_OFF,
    )
    async def output_off(self, call: CallContext, args: OutputOffArgs) -> SafeReport:
        """Turn the generator's output off and check that it stopped.
        Leave channels out to turn every output off. Never asks, and jumps the
        queue. Reports each output as off, on or unknown, as read after the
        turn-off: only a reading of off is off. Lists the fixed outputs it
        can't switch off in cannot_switch."""
        unit = self.unit.name
        channels, lacking = self._named(args.channels)
        if not channels:
            raise ToolError(
                f"Nothing was sent: {unit} has no channel {_listed(lacking)}. It has"
                f" only {_listed(self.unit.limits)}.",
                unit=unit,
                next_step=(
                    f"Name {_listed(self.unit.limits)}, or leave channels out to turn"
                    f" every output off. bench_safe turns every output off."
                ),
            )

        def turn_off(ctx: SequenceContext) -> SafeReport:
            report = self._turn_off(ctx, channels, emergency=ctx.identity_delegated)
            for name in lacking:
                ctx.note(
                    f"{name} isn't a channel of {unit}, which has only"
                    f" {_listed(self.unit.limits)}, so there was nothing to turn off"
                    " there"
                )
            left = [ch for ch in channels if report.outputs.get(ch) != "off"]
            if left:
                read = ", ".join(f"{ch} reads {report.outputs.get(ch)}" for ch in left)
                ctx.note(f"{read} after this turn-off; {STILL_OFF}")
            return report

        route = call.authority.route
        try:
            return await call.app.workers[unit].submit(
                turn_off,
                label=f"{unit}_output_off",
                authority=call.authority,
                writes=True,
                deadline_s=TURN_OFF_S,
                priority=Priority.SAFE,
                allow_unhealthy=route == "safe",
            )
        except Exception as error:
            raised = self._failed_stop(call, error, lacking)
            if raised is error:
                raise
            raise raised from error

    def _link_error(self, error: OSError, action: str) -> ToolError:
        unit = self.unit.name
        notes = getattr(error, "__notes__", ())
        raised = ToolError(
            f"{unit}'s link failed during {action} ({_described(error)})",
            unit=unit,
            next_step=None if any("bench_safe" in n for n in notes) else STILL_OFF,
        )
        for note in notes:
            raised.add_note(note)
        return raised

    def _failed_stop(
        self, call: CallContext, error: Exception, lacking: list[str]
    ) -> Exception:
        """What a failed output_off raises: every failed stop names bench_safe,
        which still works, and the panel too while the link can't be cleared.
        A bare OSError becomes a ToolError, which the server shows."""
        unit = self.unit.name
        stop = self.panel_stop()
        raised: Exception = error
        if isinstance(error, OSError):
            raised = self._link_error(error, "the turn-off")
        for name in lacking:
            raised.add_note(
                f"{name} isn't a channel of {unit}, which has only"
                f" {_listed(self.unit.limits)}"
            )
        shown = [
            str(raised),
            getattr(raised, "next_step", None) or "",
            *getattr(raised, "__notes__", ()),
        ]
        # The worker adds the fallback on most routes, but not on every refusal.
        if not any("bench_safe" in text for text in shown):
            raised.add_note(STILL_OFF)
        standing = self._panel_notice(self.unit.limits)
        uncleared = self._cannot_clear(error) or standing in (
            call.app.workers[unit].state.notices
        )
        if uncleared and not any(stop in text for text in shown):
            raised.add_note(f"If {unit}'s output may be on: {stop}")
        return raised

    def _cannot_clear(self, error: BaseException | None) -> bool:
        """Whether the family says a fault behind ``error`` left the link
        uncleared."""
        seen: set[int] = set()
        while error is not None and id(error) not in seen:
            if self.cannot_clear(error):
                return True
            seen.add(id(error))
            error = error.__cause__ or error.__context__
        return False

    @tool(name="trigger", title="Trigger the generator", effect=Effect.CONFIGURE)
    async def trigger(self, call: CallContext, args: ToolInput) -> ToolResult:
        """Send the generator a manual trigger for a burst or sweep."""
        raise ToolError("Manual triggering is unavailable.")

    def _waveforms(self) -> WaveformHooks:
        if not isinstance(self, WaveformHooks):
            raise ToolError("Waveform memory is unavailable on this generator.")
        return self

    def _check_edit_memory(self, ctx: SequenceContext) -> None:
        for channel in self.unit.limits:
            output = self.read_output(ctx, channel)
            if output == "off":
                continue
            selected = self._waveforms().selected_waveforms(ctx, channel)
            if selected is None or "edit" in selected:
                raise ToolError(
                    f"{channel} is {output} and may play edit memory.",
                    next_step="Turn the output off before loading a waveform.",
                )

    @tool(name="arb_load", title="Load an arbitrary waveform", effect=Effect.CONFIGURE)
    async def arb_load(self, call: CallContext, args: ArbLoadArgs) -> ArbLoadResult:
        """Load a waveform you describe into the generator's edit memory.
        Give one cycle of sample codes in order. This replaces edit memory.
        Turn off any channel that may play it first."""
        memory = self._waveforms()
        count = len(args.points)
        data = memory.encode_waveform(args.points)

        def load(ctx: SequenceContext) -> ArbLoadResult:
            with ctx.report_writes_on_error(), self.write_sequence(ctx) as found:
                # Both preparing the memory and filling it change the waveform.
                self._check_edit_memory(ctx)
                ctx.check_cancelled()
                memory.prepare_waveform(ctx, count)
                self._check_errors(ctx)
                self._check_edit_memory(ctx)
                ctx.check_cancelled()
                memory.upload_waveform(ctx, data)
                self._check_errors(ctx)
                return ArbLoadResult(points=count, notes=found)

        unit = self.unit.name
        return await call.app.workers[unit].submit(
            load,
            label=f"{unit}_arb_load",
            authority=call.authority,
            writes=True,
            deadline_s=30,
        )

    @tool(
        name="arb_save", title="Save an arbitrary waveform", effect=Effect.DESTRUCTIVE
    )
    async def arb_save(self, call: CallContext, args: ArbSaveArgs) -> ArbSaveResult:
        """Save the generator's edit memory into a user slot, replacing what is there.
        Choose an unlocked slot that no channel or modulator has selected."""
        memory = self._waveforms()
        if not args.slot:
            raise ToolError("Choose a destination user slot.")
        slot = args.slot.lower()

        def save(ctx: SequenceContext) -> ArbSaveResult:
            with self.write_sequence(ctx) as found:
                locked = memory.slot_locked(ctx, slot)
                if locked is None:
                    raise ToolError(f"Could not read the lock on {slot}.")
                if locked:
                    raise ToolError(f"The destination {slot} is locked.")
                for channel in self.unit.limits:
                    selected = memory.selected_waveforms(ctx, channel)
                    if selected is None or slot in selected:
                        raise ToolError(
                            f"{channel} may play {slot}.",
                            next_step="Select another waveform before saving.",
                        )
                op_id = ctx.commit(Effect.DESTRUCTIVE, {"slot": slot}, values={})
                memory.save_waveform(ctx, slot)
                self._check_errors(ctx)
                return ArbSaveResult(slot=slot, op_id=op_id, notes=found)

        unit = self.unit.name
        return await call.app.workers[unit].submit(
            save,
            label=f"{unit}_arb_save",
            authority=call.authority,
            writes=True,
            deadline_s=30,
        )

    @tool(
        name="preview_output_on",
        title="Preview generator turn-on",
        effect=Effect.PASSIVE,
    )
    async def preview_output_on(self, call: CallContext, args: ToolInput) -> ToolResult:
        """Prepare the exact arguments for turning the generator's output on."""
        raise ToolError("Generator turn-on previews are unavailable.")

    @tool(name="output_on", title="Turn the generator on", effect=Effect.ENERGIZE)
    async def output_on(self, call: CallContext, args: ToolInput) -> ToolResult:
        """Turn on the generator's output within the voltage range you approve."""
        raise ToolError("Generator turn-on is unavailable.")

    @tool(
        name="preview_set_live",
        title="Preview a live generator change",
        effect=Effect.PASSIVE,
    )
    async def preview_set_live(self, call: CallContext, args: ToolInput) -> ToolResult:
        """Prepare the exact arguments for changing the generator's live signal."""
        raise ToolError("Live signal previews are unavailable.")

    @tool(name="set_live", title="Change the live signal", effect=Effect.ENERGIZE)
    async def set_live(self, call: CallContext, args: ToolInput) -> ToolResult:
        """Change the generator's live signal and approve its new voltage range."""
        raise ToolError("Live signal changes are unavailable.")

    def _lower_policies(self, limits: LimitTables) -> tuple[LimitTables, LimitTables]:
        model = self.limits_model
        if unknown := limits.keys() - self.unit.limits.keys():
            raise ToolError(f"Unknown generator channels: {', '.join(sorted(unknown))}")
        before = {ch: dict(self.policy(ch)) for ch in limits}
        try:
            partial = {ch: model.parse_partial(ch, t) for ch, t in limits.items()}
            proposed = {ch: before[ch] | fields for ch, fields in partial.items()}
            # Classify before checking the merged range. Even a mixed change
            # must point to the marked tool for the fields that loosen.
            direction = classify(model, before, proposed)
        except LimitsError as e:
            raise ToolError(
                f"{e}. Use {self.unit.name}_limits_raise for a raise."
            ) from e
        if direction == "raise":
            raise ToolError(
                f"To loosen a bound or change the load, use {self.unit.name}_limits_raise."
            )
        if direction != "lower":
            raise ToolError("A lower must tighten at least one bound.")
        after = {}
        for ch, fields in partial.items():
            if not fields or any(before[ch][k] == v for k, v in fields.items()):
                raise ToolError(f"Every field given for {ch} must tighten a bound.")
            try:
                policy = model.merge(ch, before[ch], fields)
            except LimitsError as e:
                raise ToolError(str(e)) from e
            if problem := self.check_policy(ch, policy):
                raise ToolError(f"{ch} {problem}")
            after[ch] = dict(policy)
        return before, after

    def _lower(
        self, ctx: SequenceContext, call: CallContext, args: LowerArgs
    ) -> LimitsResult:
        yield_to_turn_off(ctx)
        call.app.check_writable_bench()
        unit = self.unit.name
        row = self._configured_row(self.unit)
        before, after = self._lower_policies(args.limits)
        change = format_change(row, unit, before, after)
        for ch, policy in after.items():
            output = self.output_now(ctx, ch)
            if output == "off":
                continue
            bounds = resolve_limits(row, policy)
            current = self._channel(ctx, ch, output=output)
            if current.peaks is None:
                raise ToolError(
                    f"{ch} output is {output} and its peaks are unknown. {change}",
                    next_step=f"Check {unit}_status. Use {unit}_configure with an "
                    "empty change to restore the declared load and Vpp display, "
                    "even while the output is on.",
                )
            if not current.within(row, bounds.limits):
                raise ToolError(
                    f"{ch} output is {output} and its peaks are outside the proposed "
                    f"range. {change}",
                    next_step=f"Turn it off with {unit}_output_off or narrow its levels "
                    f"first with {unit}_configure while off.",
                )
        yield_to_turn_off(ctx)
        pending = prepare_limits(call, unit, "limits_lower", before, after, change)
        yield_to_turn_off(ctx)
        op_id = ctx.record_change("limits_lower", pending.record())
        outcome = {"file": "unchanged"}
        status = "unknown"
        try:
            ctx.check_cancelled()
            result = pending.publish(ctx, call, op_id, outcome, revoke="limits lowered")
            status = "done"
            return result
        except (Cancelled, ToolError) as e:
            if outcome["file"] == "unchanged":
                status = "failed"
            outcome["reason"] = str(e)
            raise
        finally:
            ctx.record_outcome(op_id, status, outcome)

    @tool(
        name="limits_lower", title="Tighten generator limits", effect=Effect.CONFIGURE
    )
    async def limits_lower(self, call: CallContext, args: LowerArgs) -> LimitsResult:
        """Tighten the generator's limits in the bench file and running service.
        Give only the changed bounds per channel. Decrease high or increase low
        in volts at the declared load. Unless the output reads off, its peaks
        must fit. Ends all grants covering the unit."""
        unit = self.unit.name
        return await call.app.workers[unit].submit(
            lambda ctx: self._lower(ctx, call, args),
            label=f"{unit}_limits_lower",
            authority=call.authority,
            writes=True,
            deadline_s=30,
        )

    def _check_load_change(self, outputs: dict[str, OutputState]) -> None:
        problems = [
            f"{ch} is {state}" for ch, state in outputs.items() if state != "off"
        ]
        if problems:
            raise ToolError(
                "Every output must read off to change the load. " + ", ".join(problems),
                next_step=f"Turn the outputs off with {self.unit.name}_output_off first.",
            )

    def _raise(
        self, ctx: SequenceContext, call: CallContext, args: RaiseArgs
    ) -> LimitsResult | FailedRaise:
        app, unit = call.app, self.unit.name
        yield_to_turn_off(ctx)
        app.check_writable_bench()
        before = self._complete_policies(args.before)
        after = self._complete_policies(args.after)
        # Refuse stale or unapproved requests before preparing a file. The
        # commit gate runs the same checks on both sides of the synced intent.
        app.authorize_limits(ctx.authority, unit, ctx.unit.generation, before, after)
        change = format_change(self._configured_row(self.unit), unit, before, after)
        if problem := checked_text_problem(
            [args.change],
            [change],
            mismatch=f"Copy the change line exactly from {unit}_status. Expected {change}",
        ):
            raise ToolError(problem)
        load_changed = any(before[ch]["load"] != after[ch]["load"] for ch in before)
        if load_changed:
            self._check_load_change(self._read_outputs(ctx))
        yield_to_turn_off(ctx)
        pending = prepare_limits(call, unit, "limits_raise", before, after, change)

        def recheck() -> str | None:
            self.identify(ctx)
            outputs = self._read_outputs(ctx)
            if before != {ch: self.policy(ch) for ch in self.unit.limits}:
                return "The limits changed after the intent was written."
            if load_changed:
                self._check_load_change(outputs)
            return None

        cleared = tuple(app.hand_raised.get(unit, ()))
        yield_to_turn_off(ctx)
        op_id = ctx.commit_limits(before, after, pending.detail(), recheck=recheck)
        outcome = {"file": "unchanged"}
        try:
            result = pending.publish(
                ctx,
                call,
                op_id,
                outcome,
                revoke="load changed" if load_changed else None,
            )
        except ToolError as e:
            outcome["reason"] = str(e)
            ctx.set_outcome(
                "failed" if outcome["file"] == "unchanged" else "unknown", outcome
            )
            return FailedRaise(e)
        ctx.set_outcome("done", outcome)
        for line in cleared:
            ctx.note(
                f"This raise cleared the notice '{line}'. "
                "Beamfind recorded the new limits as its own."
            )
        return result

    @tool(
        name="limits_raise",
        title="Raise generator limits",
        effect=Effect.ENERGIZE,
        armable=False,
    )
    async def limits_raise(self, call: CallContext, args: RaiseArgs) -> LimitsResult:
        """Loosen voltage limits or change the declared load in the bench file
        and running service. Give high, low and load on every channel in before
        and after. Copy change exactly from status with the proposed after.
        A load change requires every output off and ends all grants covering
        the unit. Tighten bounds separately. Each raise needs prompt approval."""
        unit = self.unit.name
        result = await call.app.workers[unit].submit(
            lambda ctx: self._raise(ctx, call, args),
            label=f"{unit}_limits_raise",
            authority=call.authority,
            writes=True,
            deadline_s=30,
        )
        if isinstance(result, FailedRaise):
            for note in result.notes:
                result.error.add_note(note)
            raise result.error
        return result
