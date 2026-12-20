"""Generator policies and sequences. Families translate settings and replies."""

import inspect
from decimal import Decimal
from typing import ClassVar, Never

from beamfind.catalog.scpi import ParsedCommand
from beamfind.config import ConfigError, UnitConfig
from beamfind.effects import Effect
from beamfind.generator.hooks import GeneratorHooks, WaveformHooks
from beamfind.generator.levels import (
    GENERATOR_LIMITS,
    GeneratorModelRow,
    Setting,
    SignedLimits,
    contains,
    format_range,
    load_text,
    moved_settings,
    peaks,
    requested_peaks,
    resolve_limits,
)
from beamfind.generator.types import (
    ArbLoadArgs,
    ArbLoadResult,
    ArbSaveArgs,
    ArbSaveResult,
    ChannelStatus,
    ConfigureArgs,
    ConfigureResult,
    GeneratorStatus,
    OutputOffArgs,
)
from beamfind.instruments.base import (
    CallContext,
    Driver,
    OutputState,
    SafeReport,
    ToolError,
    ToolInput,
    ToolResult,
    equipment_class,
    tool,
    tool_effects,
)
from beamfind.limits import ChannelPolicy, LimitsError
from beamfind.workers import SequenceContext, UnitState


@equipment_class
class GeneratorDriver(GeneratorHooks, Driver):
    """A family owns its instrument operations. All generators share these gates."""

    models: ClassVar[tuple[GeneratorModelRow, ...]]
    output_bearing = True
    quarantine_exit = "safe"
    limits_model = GENERATOR_LIMITS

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

    def limit_notices(self) -> list[str]:
        row = self._configured_row(self.unit)
        notices = []
        for channel in row.channels:
            bounds = self.signed_limits(channel)
            if bounds.none:
                notices.append(
                    format_range(
                        row, channel, bounds.limits, bounds.load, none=bounds.none
                    )
                )
        return notices

    def resolve(self, channel: str, policy: ChannelPolicy) -> Never:
        raise NotImplementedError(
            f"{self.unit.name} needs signed ranges before it can be armed"
        )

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
        for error in self.read_errors(ctx, True):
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

    def collect_errors(self, ctx: SequenceContext) -> list[str]:
        return [e.text for e in self.read_errors(ctx, False)]

    def _channel(self, ctx: SequenceContext, channel: str) -> ChannelStatus:
        row = self._configured_row(self.unit)
        bounds = self.signed_limits(channel)
        settings = self.read_settings(ctx, channel)
        limits = self.read_limits(ctx, channel)
        output = self.read_output(ctx, channel)
        signal = peaks(row, settings, bounds.load, instrument_limits=limits)
        return ChannelStatus(
            output=output,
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

    def _status(self, ctx: SequenceContext) -> GeneratorStatus:
        identity = ctx.unit.identity
        assert identity is not None
        channels = {ch: self._channel(ctx, ch) for ch in self.unit.limits}
        notices = [*ctx.unit.notices, *self.limit_notices()]
        if ctx.frozen_notice:
            notices.append(ctx.frozen_notice)
        result = GeneratorStatus(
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
    async def status(self, call: CallContext, args: ToolInput) -> GeneratorStatus:
        """Read the generator's settings, its output and its timer.
        Null readings are unknown. Peaks bound settled levels at the declared load,
        including readback rounding. Nominal peaks use the displayed values.
        The display load and the instrument's own limits are reported as read."""
        unit = self.unit.name
        return await call.app.workers[unit].submit(
            self._status,
            label=f"{unit}_status",
            authority=call.authority,
            writes=False,
            deadline_s=30,
        )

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

    def _check_errors(self, ctx: SequenceContext) -> None:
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
            self.set_load(ctx, channel, load)
            self._check_errors(ctx)
        if change_unit:
            ctx.check_cancelled()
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
            for name in self._off_order(changes, current):
                value = changes[name]
                self.require_off(channel, current.output)
                self.require_basis(current)
                if value is True:
                    self.require_internal(current, name)
                ctx.check_cancelled()
                previous = current.settings
                expected = self.write_setting(ctx, channel, name, value, previous)
                self._check_errors(ctx)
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
        return await call.app.workers[unit].submit(
            lambda ctx: self._configure(ctx, channel, changes),
            label=f"{unit}_configure",
            authority=call.authority,
            writes=True,
            deadline_s=30 + 2 * len(changes),
        )

    # Until a stop can be verified, never claim one or infer an idle bench.
    def snapshot(self, ctx: SequenceContext) -> dict:
        return {"channels": {ch: {"live": "unknown"} for ch in self.unit.limits}}

    def busy_reasons(self, state: UnitState) -> list[str]:
        return [
            *super().busy_reasons(state),
            f"{state.name} outputs have not been verified off",
        ]

    def _unverified_stop(self) -> SafeReport:
        return SafeReport(
            unit=self.unit.name,
            outputs=dict.fromkeys(self.unit.limits, "unknown"),
            cannot_switch=list(self.fixed_outputs().values()),
            errors=[
                f"Remote turn-off is unavailable. Nothing was sent. {self.panel_stop()}"
            ],
        )

    def make_safe(self, ctx: SequenceContext) -> SafeReport:
        ctx.skip_error_collection()
        return self._unverified_stop()

    def emergency_off(self, ctx: SequenceContext) -> SafeReport:
        ctx.skip_error_collection()
        return self._unverified_stop()

    @tool(name="output_off", title="Turn the generator off", effect=Effect.CONFIGURE)
    async def output_off(self, call: CallContext, args: OutputOffArgs) -> SafeReport:
        """Turn the generator's output off and check that it stopped.
        Remote turn-off is unavailable. Check the output at the panel."""
        return self._unverified_stop()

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

    @tool(
        name="limits_lower", title="Tighten generator limits", effect=Effect.CONFIGURE
    )
    async def limits_lower(self, call: CallContext, args: ToolInput) -> ToolResult:
        """Tighten the generator's voltage limits."""
        raise ToolError("Generator limit changes are unavailable.")

    @tool(
        name="limits_raise",
        title="Raise generator limits",
        effect=Effect.ENERGIZE,
        armable=False,
    )
    async def limits_raise(self, call: CallContext, args: ToolInput) -> ToolResult:
        """Loosen the generator's voltage limits or change its declared load."""
        raise ToolError("Generator limit changes are unavailable.")
