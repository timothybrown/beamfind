"""Generator policies and sequences. Families translate settings and replies."""

import json
import math
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from decimal import Decimal
from pathlib import Path
from typing import Any, ClassVar, NoReturn

import anyio.to_thread

from beamfind.approval_text import checked_text_problem
from beamfind.arming import NO_TIMER_UNDER_GRANT, LevelRange, outside_limits
from beamfind.catalog.scpi import ParsedCommand
from beamfind.config import ConfigError, UnitConfig
from beamfind.cover import Cover, CoverBook
from beamfind.effects import Effect
from beamfind.generator.hooks import GeneratorHooks, WaveformHooks
from beamfind.generator.levels import (
    GENERATOR_LIMITS,
    GeneratorModelRow,
    Levels,
    Setting,
    Settings,
    SignedLimits,
    contains,
    format_change,
    format_range,
    load_text,
    moved_settings,
    peaks,
    resolve_limits,
)
from beamfind.generator.limit_changes import LIMITS_WORDS
from beamfind.generator.live import (
    COVER_REASONS,
    DEFAULT_TIMER_S,
    GRANT_SLACK_S,
    TimerBook,
    approval_notes,
    clock_text,
    describe,
    hull,
    intersect,
    level_order,
    predict,
    proposed_envelope,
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
    InstrumentError,
    LimitsResult,
    LimitTables,
    LowerArgs,
    OutputOffArgs,
    OutputOnArgs,
    OutputOnResult,
    PreviewOnArgs,
    PreviewOnResult,
    PreviewSetLiveArgs,
    PreviewSetLiveResult,
    RaiseArgs,
    SetLiveArgs,
    SetLiveResult,
    SignalChange,
    StatusArgs,
    TriggerArgs,
    TriggerResult,
)
from beamfind.generator.waveform_file import read_waveform
from beamfind.instruments.base import (
    IDN_ENTRY,
    CallContext,
    Driver,
    Identity,
    OutputState,
    SafeReport,
    ToolError,
    check_hooks,
    check_kept,
    equipment_class,
    inherits,
    own_methods,
    tool,
    tool_effects,
)
from beamfind.limit_changes import (
    CheckedRaise,
    FailedRaise,
    complete_policies,
    lower_limits,
    lower_policies,
    raise_limits,
    settled,
)
from beamfind.limits import ChannelPolicy, LimitsError, classify
from beamfind.output import readings as output_readings
from beamfind.output.approved import ApprovedChange
from beamfind.service_timer import TimerHooks, TimerPlan, TimerStopped
from beamfind.transports.base import AmbiguousIO, DeviceGone, NotSent, TransportError
from beamfind.words import listed
from beamfind.workers import (
    Health,
    Refused,
    SequenceContext,
    UnitState,
)

# A link clear, the identity check, every OFF and every read, with room to spare.
TURN_OFF_S = 30.0
# Why a turn-on whose timer had started sent no ON, each part of a sentence.
TIMER_GONE = ("the timer's deadline passed", "the service timer stopped")
# The last of a grant's notes: what bounds an armed output's time on, and what its
# turn-off depends on, kept short.
GRANT_TIMER_NOTE = (
    "Each armed turn-on or live change sets a timer, due by the grant's expiry if it"
    " has one. Turning off needs Beamfind running, the computer awake and {} connected."
)


def _described(error: BaseException) -> str:
    return f"{type(error).__name__}: {error}" if str(error) else type(error).__name__


@equipment_class
class GeneratorDriver(GeneratorHooks, Driver):
    """A family owns its instrument operations. All generators share these gates."""

    models: ClassVar[tuple[GeneratorModelRow, ...]]
    instrument_label = "generator"
    output_bearing = True
    quarantine_exit = "safe"
    over_network = True  # shown by tests/test_behind_adapter.py
    limits_model = GENERATOR_LIMITS
    locks_panel: ClassVar[bool] = True  # whether a command locks the panel and reads it
    timer: TimerBook | None = None
    # The sequence that the stored readings are from.
    _recorded: SequenceContext | None = None
    # The model that identified itself last.
    _identified: GeneratorModelRow | None = None
    # The connection whose error queue was drained since the link's last clear.
    _quiet_generation: int | None = None
    # Readings and covers held only for this direct identity query.
    _held: tuple[SequenceContext, object, float | None, dict[str, Cover]] | None = None
    # A channel's cover held only for this direct output query: back on a
    # reading of on, ended by any other reading or a read that fails.
    _held_cover: tuple[SequenceContext, Cover] | None = None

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
        ratings: dict[frozenset[str], tuple] = {}
        for row in cls.models:
            own = (row.source_ohms, row.open_peak_v, row.load_range, row.resolution_v)
            if row.supported and own != ratings.setdefault(
                frozenset(row.channels), own
            ):
                raise TypeError(
                    "supported models with the same channels must share their ratings: the"
                    " bench file's limits are judged before the model is known"
                )
        for name in ("check_parsed", "check_wire", "live_predicates", "check_limits"):
            if inherits(cls, Driver, name):
                raise TypeError(f"the family must implement {name} for direct commands")
        hooks = WaveformHooks if issubclass(cls, WaveformHooks) else GeneratorHooks
        check_hooks(cls, hooks, hooks.__abstractmethods__)
        check_kept(
            cls,
            GeneratorDriver,
            own_methods(GeneratorDriver),
            "which belongs to the generator class: a family doesn't change it",
        )
        if tool_effects(cls) != tool_effects(GeneratorDriver):
            raise TypeError("the generator class declares all generator tools")

    # The layout is known from the bench file even before identification, and so are the
    # ratings that limits go by, which all models with that layout share (check_class).
    def _configured_row(self, unit: UnitConfig) -> GeneratorModelRow:
        if self._identified is not None and unit is self.unit:
            return self._identified
        supported = [r for r in self.models if r.supported]
        rows = [r for r in supported if set(r.channels) == unit.limits.keys()]
        if not rows:
            wanted = " or ".join(", ".join(r.channels) for r in supported)
            given = ", ".join(unit.limits) or "no channels"
            raise ConfigError(
                f"Generator {unit.name} needs limits for {wanted}. You supplied {given}."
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
        if not row.supported:
            return f"Beamfind doesn't support the {row.idn_model} yet"
        if set(row.channels) != self.unit.limits.keys():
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
        is always live and what a timed stop needs."""
        unit = self.unit.name
        return [
            *(f"{unit} {line}" for line in self.limit_lines(ranges=ranges)),
            *(f"{unit}: {line}" for line in self.always_live()),
            f"{unit}: {GRANT_TIMER_NOTE.format(listed(self.can_fail))}",
        ]

    # untested: sdg-harmonics-unread
    def _unseen(self, currents: Mapping[str, ChannelStatus]) -> list[str]:
        said = (self.unseen(ch, c.settings) for ch, c in currents.items())
        return [line for line in said if line]

    # untested: sdg-burst-rests
    def _rests(self, currents: Mapping[str, ChannelStatus]) -> list[str]:
        said = (self.rests(ch, c.settings) for ch, c in currents.items())
        return [line for line in said if line]

    # untested: sdg-harmonics-unread
    def _require_shown(
        self, ctx: SequenceContext, currents: Mapping[str, ChannelStatus], tool: str
    ) -> None:
        """An armed call shows the user no notes, whenever its grant was approved."""
        if ctx.authority.route == "arming" and self._unseen(currents):
            raise ToolError(
                f"Use {self.unit.name}_{tool} without the grant, so that you see what"
                " Beamfind can't read.",
                unit=self.unit.name,
            )

    def _notes(self, currents: Any, *terms: Any, change: bool = False) -> list[str]:
        """``approval_notes`` of this generator, by the link that it has, and what
        ``currents`` can't say."""
        link = listed(self.can_fail)
        shows = {ch: current.settings for ch, current in currents.items()}
        how = {"change": change, "link": link, "settings": shows}
        lines = approval_notes(*terms, self.always_live(), **how)
        lines += self._unseen(currents) + self._rests(currents)
        return [*lines, *([self.approval_caveat] if self.approval_caveat else [])]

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
        if locked is not False and self.locks_panel:
            raise ToolError(
                "Beamfind could not confirm that the generator's panel is unlocked.",
                next_step=self.panel_stop(),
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
                self._end_covers()
                self._record(ctx, {}, whole=True)
                raise
            ctx.note(f"the error queue couldn't be read at the end: {e}")
            return []
        except BaseException:
            self._end_covers()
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
        unknown = self.peaks_unknown(settings)
        signal = (
            peaks(row, settings, bounds.load, instrument_limits=limits)
            if unknown is None
            else None
        )
        return ChannelStatus(
            output=output,
            timer=self.timer.view(channel) if self.timer else None,
            output_reason=None
            if output != "unknown"
            else self.unknown_because(channel) or "The output state could not be read.",
            settings=settings,
            external_inputs=self.external_inputs(settings),
            declared_load=bounds.load,
            nominal_peaks=peaks(row, settings, bounds.load, readback=False)
            if signal
            else None,
            peaks=signal,
            peaks_reason=None
            if signal
            else unknown
            or (
                "Beamfind cannot calculate the peaks. Check the waveform, load,"
                " peak-to-peak voltage and generator limits."
            ),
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
        return complete_policies(self, tables, LIMITS_WORDS)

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
        self,
        ctx: SequenceContext,
        after: LimitTables | None = None,
        arming: object | None = None,
    ) -> GeneratorStatus:
        identity = ctx.unit.identity
        assert identity is not None
        change = self._proposed_change(after) if after is not None else None
        channels = {ch: self._channel(ctx, ch) for ch in self.unit.limits}
        for ch, current in channels.items():
            channels[ch] = self._shown_covered(ctx, ch, current, arming)
        notices = [*ctx.unit.notices, *self.limit_notices(), *self._unseen(channels)]
        if (coupled := self.coupling(ctx)) is not None:
            notices.append(coupled)
        if (
            after is not None
            and any(after[ch]["load"] != s.declared_load for ch, s in channels.items())
            and any(s.output != "off" for s in channels.values())
        ):
            unit = self.unit.name
            notices.append(
                f"{unit}_limits_raise requires every switchable output to read off"
                f" before a load change. Use {unit}_output_off and verify with"
                f" {unit}_status.{self._fixed_live()}"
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
                lambda ctx: self._status(
                    ctx, args.after, getattr(call.app, "arming", None)
                ),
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
        way = f"Use {unit}_set_live." if output == "on" else f"Use {unit}_status."
        if output == "unknown":
            way = self.unknown_because(channel) or way
        raise ToolError(
            f"{channel} is {output}. {way}",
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
            raise self._peaks_unknown(settings)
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
        if self.peaks_unknown(current.settings) is not None:
            raise self._peaks_unknown(current.settings)
        load = current.declared_load
        change_load = current.settings["load"] != load
        change_unit = current.settings["unit"] != "Vpp"
        if (change_load or change_unit) and current.output != "off":
            self._require_live(channel, {"load": load}, current)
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
            raise self._peaks_unknown(current.settings)

    def _peaks_unknown(self, settings: Settings) -> ToolError:
        """In the family's own words, if it has any for these settings."""
        why = self.peaks_unknown(settings) or "The signal peaks are unknown."
        return ToolError(f"{why} Check {self.unit.name}_status.")

    def _require_independent(self, ctx: SequenceContext) -> None:
        """Before the first write of a call that sets a channel or turns one on."""
        if (coupled := self.coupling(ctx)) is not None:
            raise ToolError(
                f"{coupled} Nothing was sent.",
                unit=self.unit.name,
                next_step=f"After that, check {self.unit.name}_status.",
            )

    def _require_live(
        self, channel: str, changes: dict[str, Setting], current: ChannelStatus
    ) -> None:
        problem = self.live_problem(channel, changes, current.settings)
        if problem is not None:
            raise ToolError(
                f"{problem} None of these settings was sent.", unit=self.unit.name
            )

    def _next_off(
        self, changes: dict[str, Setting], current: ChannelStatus
    ) -> list[str]:
        """What can go out before the generator has to be read for the rest."""
        first = self.comes_first(changes, current.settings)
        return self._off_order(changes, current) if first is None else [first]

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
            first = "low" if total < 2 * Decimal(str(old)) else None
            if first := self.first_end(changes, current.settings) or first:
                order.remove(first)
                order.insert(order.index("low" if first == "high" else "high"), first)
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

    def _require_frequency(
        self, changes: dict[str, Setting], settings: Settings
    ) -> None:
        """Refuse a frequency past the family's ceiling for the shape the change
        leaves, before anything of it is sent."""
        frequency, shape = changes.get("frequency"), changes.get("shape")
        if shape is None:
            shape = settings.get("shape")
        if not isinstance(frequency, int | float) or shape is None:
            return
        ceiling = self.frequency_ceiling(shape)
        if ceiling is not None and frequency > ceiling:

            def hz(value: float) -> str:
                return f"{Decimal(str(value)).normalize():f} Hz"

            raise ToolError(
                f"{self.unit.name} takes a {shape} signal up to {hz(ceiling)}, not"
                f" {hz(frequency)}. Nothing of this change was sent.",
                unit=self.unit.name,
                next_step="Choose a frequency at or below that, or another shape.",
            )

    def require_range(
        self,
        changes: dict[str, Setting],
        current: ChannelStatus,
        sent: str = "None of these settings was sent.",
    ) -> None:
        """Refuse what the family's ``range_problem`` objects to, before any of it is
        sent."""
        problem = self.range_problem(changes, current.settings)
        if problem is not None:
            raise ToolError(f"{problem} {sent}", unit=self.unit.name)

    def _configure(
        self,
        ctx: SequenceContext,
        channel: str,
        changes: dict[str, Setting],
        arming: object | None = None,
    ) -> ConfigureResult:
        row = self._configured_row(self.unit)
        with ctx.report_writes_on_error(), self.write_sequence(ctx) as found:
            self._read_others(ctx, [channel])
            self._require_independent(ctx)
            before = self._channel(ctx, channel)
            self._require_frequency(changes, before.settings)
            if changes and before.output != "off":
                # Only under this session's cover, from a signal inside it.
                return self._live_configure(
                    ctx, channel, changes, before, list(found), arming
                )
            if changes:
                current = self.prepare_off(ctx, channel, before, changes)
                changes = changes | self.goes_along(changes, current.settings)
                self.require_range(changes, current)
            else:
                current = self.display_basis(ctx, channel, before)
            # A display repair can change how levels read. Report unrelated
            # changes too, even when the caller requested no signal writes.
            moved = moved_settings(row, before.settings, current.settings) - {
                "load",
                "unit",
            }
            side_effects = moved & {"amplitude", "offset", "high", "low"}
            unexpected = moved - side_effects
            rest, order = changes.copy(), self._next_off(changes, current)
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
                if current.settings.get(name) is None:
                    raise ToolError(
                        f"{name} could not be read back. Check {self.unit.name}_status."
                    )
                if not self.setting_matches(name, value, current.settings):
                    raise ToolError(
                        f"{name} did not read back as requested. Sent {value!r}, "
                        f"read {current.settings[name]!r}. Check {self.unit.name}_status."
                    )
                del rest[name]
                if rest and index == len(order):
                    verb = "was" if len(order) == 1 else "were"
                    only = f"Only the {listed(order)} {verb} set."
                    self.require_range(rest, current, only)
                    order += self._next_off(rest, current)
            notes = [*found, *self.moved_since(changes, current.settings)]
            if "burst_idle" in changes:
                notes += self._rests({channel: current})
            # The one rule every check uses: the peaks as the generator displays
            # them, at its resolution. What was sent may have digits the
            # display doesn't show; the turn-on judges the display, and so
            # does this note.
            limits = self.signed_limits(channel).limits
            if not current.within(row, limits):
                why = (
                    "unknown" if current.peaks is None else f"outside {current.limits}"
                )
                notes.append(
                    f"The peaks at the generator's resolution are {why}. "
                    f"{self.unit.name}_output_on would refuse."
                )
            return ConfigureResult(
                channel=channel,
                before=self._shown_covered(ctx, channel, before, arming),
                after=self._shown_covered(ctx, channel, current, arming),
                side_effects=sorted(side_effects),
                unexpected=sorted(unexpected),
                notes=notes,
            )

    @tool(name="configure", title="Configure the generator", effect=Effect.CONFIGURE)
    async def configure(
        self, call: CallContext, args: ConfigureArgs
    ) -> ConfigureResult:
        """Change the generator's signal, including live changes within this session's approved range.
        Give frequencies in Hz, times in seconds, phase in radians, levels in
        volts and amplitude in Vpp. Modulation must be internal. While on, each
        step must fit the range approved by output_on or set_live and the bench limits.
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
        arming = getattr(call.app, "arming", None)
        try:
            return await call.app.workers[unit].submit(
                lambda ctx: self._configure(ctx, channel, changes, arming),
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
        """Store fresh output readings as ``output_readings.store`` does. The first of a
        sequence leaves every other output unknown, since somebody may have used the
        panel after they were read."""
        whole = whole or self._recorded is not ctx
        self._recorded = ctx
        observed = self.timer.wall() if self.timer else time.time()
        timed = output_readings.store(
            ctx.unit, self.unit.limits, readings, self.timer, observed, whole=whole
        )
        # A reconnect drops ownership, but the timer follows the instrument.
        ctx.unit.turned_on_by = {**ctx.unit.turned_on_by, **timed}
        channels = ctx.unit.snapshot["channels"]
        if readings and all(c["live"] == "off" for c in channels.values()):
            self._withdraw_panel_notice(ctx)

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
            reading = self.read_output(ctx, channel)
        except BaseException:
            self._end_covers([channel])
            self._forget(ctx, channel)
            raise
        if reading != "on":
            self._end_covers([channel])
        return reading

    def _read_others(self, ctx: SequenceContext, channels: Iterable[str]) -> None:
        """The outputs that a call on ``channels`` isn't about, before it goes on. One that
        isn't on any more loses its cover. With one output there are no others."""
        for ch in self.unit.limits:
            if ch not in channels:
                self.output_now(ctx, ch)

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
                self._recorded = None  # an earlier sequence read them
                self._covers().update(held[3])
            return
        # Every output reading, the class's own and direct ones, is the latest.
        channel = self.output_entry(entry_id, ctx.asked)
        if channel in self.unit.limits:
            held, self._held_cover = self._held_cover, None
            reading = self.output_state(reply, channel)
            if reading != "on":
                self._end_covers([channel])
            elif held is not None and held[0] is ctx and held[1].channel == channel:
                self._covers().setdefault(channel, held[1])
            self._record(ctx, {channel: reading})

    def before_query(self, ctx: SequenceContext, parsed: ParsedCommand) -> None:
        # A direct reading replaces the output's, even if it fails; an identity
        # check that fails leaves the connection unidentified.
        if parsed.entry.id == IDN_ENTRY:
            self._held = (
                ctx,
                ctx.unit.snapshot,
                ctx.unit.snapshot_at,
                self._covers().copy(),
            )
            self._end_covers()
            self._record(ctx, {}, whole=True)
        elif (
            channel := self.output_entry(parsed.entry.id, parsed.args)
        ) in self.unit.limits:
            # The cover ends unless the reply reads on: a read that fails,
            # even one that leaves the link usable, leaves it ended.
            cover = self._covers().get(channel)
            self._held_cover = None if cover is None else (ctx, cover)
            self._end_covers([channel])
            self._forget(ctx, channel)

    def before_direct(self, ctx: SequenceContext, parsed: ParsedCommand) -> None:
        self._record(ctx, {}, whole=True)

    def identify(self, ctx: SequenceContext) -> Identity:
        # Until this identity is accepted, nothing read before it stands. Then the covers
        # of this same connection do: behind an adapter, each call asks who is there.
        self._held = self._held_cover = None
        covers = self._covers().copy()
        self._end_covers()
        self._record(ctx, {}, whole=True)
        identity = super().identify(ctx)
        self._identified = identity.row
        for channel, cover in covers.items():
            if cover.generation == ctx.unit.generation:
                self._covers()[channel] = cover
        # It answered on a link that opened or cleared: the panel isn't needed.
        self._withdraw_panel_notice(ctx)
        return identity

    def snapshot(self, ctx: SequenceContext) -> dict:
        self._read_outputs(ctx)
        return ctx.unit.snapshot

    def outputs_not_off(self, ctx: SequenceContext) -> list[str]:
        return output_readings.not_off(self._read_outputs(ctx))

    def idle_read(self) -> Callable[[SequenceContext], dict | None]:
        return self._idle_snapshot

    def _idle_snapshot(self, ctx: SequenceContext) -> dict | None:
        """The outputs for the check before a restart, and nothing else: an error
        already queued is left for the next call to report. The user keeps the panel
        meanwhile, as the AFG2021 showed on the bench."""
        try:
            return None if ctx.turn_off_waiting else self.snapshot(ctx)
        finally:
            ctx.skip_error_collection()

    def busy_reasons(self, state: UnitState, *, trust_off: bool = True) -> list[str]:
        """Each output unless it is off, with the way out. Without ``trust_off``
        (``idle_read``) an off counts as unknown."""
        unit = self.unit.name
        reasons = [] if state.unreachable else super().busy_reasons(state)
        way = f"{unit}_status reads it again"
        if not trust_off:
            way += " (after bench_reclaim, if its panel was taken back)"
        busy = output_readings.not_idle(state, self.unit.limits, trust_off=trust_off)
        for ch, live in busy.items():
            found = f"last read {live}"
            if live == "off":
                found = (
                    "unknown, since it could have been turned on after the last read"
                )
            if state.health is Health.QUARANTINED:
                stop = "the generator is set aside after a fault, and"
                stop += (
                    f" {unit}_output_off or bench_safe turns it off and reads it again"
                )
            elif live == "on":
                stop = f"{way}, and {unit}_output_off requests a stop"
            else:
                stop = way
            reasons.append(f"{unit} {ch} {found}: {stop}")
        if self.timer is not None:
            reasons.extend(self.timer.busy_reasons())
        return reasons

    def _panel_notice(self, channels: Iterable[str]) -> str:
        channels = list(channels)
        stay = "stays" if len(channels) == 1 else "stay"
        return (
            f"Beamfind can't reach {self.unit.name} to send or verify a turn-off."
            f" {listed(channels)} {stay} unknown until read. {self.panel_stop()}"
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
        self._end_covers()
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
        OFF goes to each channel, ``off_gap_s`` apart, and every output is read afresh.
        One of these channels that still reads on gets OFF once more and is read again.
        That needs an answer, and the first OFFs don't. Once this
        sequence runs, no lease, drain, quarantine or reading stops it. Nothing
        here waits on the disk before an OFF."""
        # Any turn-off, by any route, ends the covers on its channels.
        self._end_covers(channels)
        unit = self.unit.name
        transport = ctx.transport
        if transport is None:
            raise ToolError("Beamfind is not connected to the generator.", unit=unit)
        if transport.poisoned:
            try:
                self._clear_link(ctx)
            except DeviceGone:
                raise
            except Exception as e:
                self._end_covers()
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

        def send(ch: str) -> None:
            readings[ch] = "unknown"  # until it's read after this
            if book is not None:
                marks[ch] = book.before_off(ch)
            with sending():
                self.send_off(ctx, ch)

        def was_read(ch: str) -> None:
            nonlocal verified
            if book is not None and ch in marks and readings[ch] == "off":
                book.verified_off(ch, marks[ch])
                verified = True

        try:
            with self.write_sequence(ctx, turning_off=True) as found:
                self._record(ctx, dict.fromkeys(channels, "unknown"))
                for ch in channels:
                    # untested: sdg-off-gap
                    if ch != channels[0] and self.off_gap_s:
                        self.sleep(self.off_gap_s)
                    send(ch)
                try:
                    for ch in self.unit.limits:
                        readings[ch] = self.output_now(ctx, ch)
                        was_read(ch)
                    # A generator can lose an OFF that comes while it still carries out
                    # something else. The reading has waited for that, so this one can't
                    # get lost the same way, nor behind the next channel's.
                    for ch in channels:
                        if readings[ch] == "on":
                            send(ch)
                            readings[ch] = self.output_now(ctx, ch)
                            was_read(ch)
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
                    else f"unknown after the turn-off: {why}"
                    if (why := self.unknown_because(ch))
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

    def _first_off(
        self, ctx: SequenceContext, channel: str, wait: bool, sending: Callable
    ) -> None:
        """The book's ``first_off``. The channel is unknown until ``turn_off_channel``
        reads it."""
        self._end_covers([channel])
        self._record(ctx, {channel: "unknown"})
        # untested: sdg-off-gap
        if wait and self.off_gap_s:
            self.sleep(self.off_gap_s)
        sending()
        self.send_off(ctx, channel)

    def service_timer(self) -> TimerHooks:
        """A generator's outputs have a service timer, which every turn-on and
        live change arms: the App makes its book at start-up (``_new_timer``),
        and the timer's item turns a channel off with ``turn_off_channel``."""
        going = self.timer is not None and self.timer.stopping()
        return TimerHooks(
            new_book=self._new_timer,
            turn_off=self.turn_off_channel,
            clean_stop=self._clean_stop if going else None,
        )

    def _clean_stop(self, ctx: SequenceContext) -> bool:
        """As the service stops, one more OFF for what somebody's stop hasn't read off
        yet. Every other output stays as it is."""
        going = self.timer.stopping()
        if not going:
            ctx.skip_error_collection()
            return False
        outputs = self._turn_off(ctx, going, emergency=ctx.identity_delegated).outputs
        for channel in going:
            if outputs[channel] == "off":
                self.timer.stop_over(channel)
        return True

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
        """The generator's book, kept as ``timer``: for the instrument's serial
        and every channel, refreshing ``state``'s timer flags whenever the
        obligations change."""
        self.timer = TimerBook(
            unit,
            self.unit.known_as,
            self.unit.limits,
            state_dir,
            clock=clock,
            wall=wall,
            edit_notices=edit_notices,
            on_change=on_change,
            on_update=lambda: output_readings.refresh_timers(state, self.timer),
        )
        self.timer.first_off = self._first_off
        return self.timer

    def make_safe(self, ctx: SequenceContext) -> SafeReport:
        return self._everything_off(ctx, emergency=False)

    def emergency_off(self, ctx: SequenceContext) -> SafeReport:
        """Clear the connection to a quarantined or wedged generator and check
        its identity. Request a stop on each switchable output and read it."""
        return self._everything_off(ctx, emergency=True)

    def _everything_off(self, ctx: SequenceContext, *, emergency: bool) -> SafeReport:
        report = self._turn_off(ctx, list(self.unit.limits), emergency=emergency)
        for channel, state in report.outputs.items():
            if state != "off":
                ctx.note(f"{channel} reads {state} after this. {self.panel_stop()}")
        return report

    @tool(
        name="output_off",
        title="Turn off generator outputs",
        effect=Effect.CONFIGURE,
    )
    async def output_off(self, call: CallContext, args: OutputOffArgs) -> SafeReport:
        """Ask the generator to turn off one or more outputs and check whether each reads off.
        Fixed outputs stay live. Omit channels to request a
        stop on all switchable outputs. This jumps the queue without asking, and works
        past leases, a restart and faults. Another session or a grant can turn an
        output on again. The result says so.
        Check each reading for off, on or unknown. See cannot_switch for fixed outputs."""

        def stop(ctx: SequenceContext, named: list[str] | None) -> SafeReport:
            channels = named or list(self.unit.limits)
            report = self._turn_off(ctx, channels, emergency=ctx.identity_delegated)
            left = [ch for ch in channels if report.outputs.get(ch) != "off"]
            if left:
                read = ", ".join(f"{ch} reads {report.outputs.get(ch)}" for ch in left)
                ctx.note(f"{read} after this turn-off. {self.stop_failed()}")
            return report

        return await self.own_stop(
            call, args.channels, self.unit.limits, stop, deadline_s=TURN_OFF_S
        )

    def _link_error(self, error: OSError, action: str) -> ToolError:
        unit = self.unit.name
        notes = getattr(error, "__notes__", ())
        raised = ToolError(
            f"{unit}'s link failed during {action} ({_described(error)})",
            unit=unit,
            next_step=None
            if any("bench_safe" in n for n in notes)
            else self.stop_failed(),
        )
        for note in notes:
            raised.add_note(note)
        return raised

    def _waveforms(self) -> WaveformHooks:
        if not isinstance(self, WaveformHooks):
            unit = self.unit.name
            raise ToolError(
                "Waveform memory is unavailable on this generator. Choose one of its own"
                f" shapes with {unit}_configure."
            )
        return self

    def _check_edit_memory(self, ctx: SequenceContext) -> None:
        for channel in self.unit.limits:
            # Through output_now: a read that fails ends the channel's cover.
            output = self.output_now(ctx, channel)
            if output == "off":
                continue
            # untested: afg-cut-upload
            if self.unit.address is not None:
                raise ToolError(
                    f"{channel} is {output}, and if an upload over the network is cut"
                    " short, the generator may not take a turn-off.",
                    next_step=f"Call {self.unit.name}_output_off, then load it again.",
                )
            selected = self._waveforms().selected_waveforms(ctx, channel)
            if selected is None or "edit" in selected:
                raise ToolError(
                    f"{channel} is {output} and may play edit memory.",
                    next_step="Turn the output off before loading a waveform.",
                )

    @tool(
        name="arb_load",
        title="Replace the generator's working waveform",
        effect=Effect.CONFIGURE,
    )
    async def arb_load(self, call: CallContext, args: ArbLoadArgs) -> ArbLoadResult:
        """Replace the waveform in the generator's editing area with one cycle of sample codes.
        Before loading, turn off any channel that may play the waveform in the
        editing area. Give points inline or use a file on the Beamfind host.
        Use UTF-8 text or CSV up to 4 MiB with one sample code per line,
        optionally after an index or time column. A header must contain a word.
        Numbers alone are data. Since pandas labels an unnamed column 0,
        name the column or pass header=False."""
        memory = self._waveforms()
        points = args.points
        file_note = None
        if args.file is not None:
            if "points" in args.model_fields_set:
                raise ToolError("Give either file or points, not both.")
            points, file_note = await anyio.to_thread.run_sync(
                read_waveform,
                args.file,
                memory,
                limiter=call.app.disk_read_limiter,
                abandon_on_cancel=True,
            )
        count = len(points)
        data = memory.encode_waveform(points)

        def load(ctx: SequenceContext) -> ArbLoadResult:
            if not hasattr(ctx.transport, "send_bytes"):
                raise ToolError("This link can't carry a waveform. Nothing was sent.")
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
        result = await call.app.workers[unit].submit(
            load,
            label=f"{unit}_arb_load",
            authority=call.authority,
            writes=True,
            deadline_s=30,
        )
        if file_note is not None:
            result.notes.append(f"{file_note} {count} points loaded.")
        return result

    @tool(
        name="arb_save",
        title="Overwrite a saved generator waveform",
        effect=Effect.DESTRUCTIVE,
    )
    async def arb_save(self, call: CallContext, args: ArbSaveArgs) -> ArbSaveResult:
        """Overwrite a user slot with the waveform in the generator's editing area.
        Choose an unlocked slot that no channel or modulator has selected."""
        memory = self._waveforms()
        if not args.slot:
            raise ToolError("Choose a destination user slot.")
        slot = args.slot.lower()

        def save(ctx: SequenceContext) -> ArbSaveResult:
            with self.write_sequence(ctx) as found:
                locked = memory.slot_locked(ctx, slot)
                if locked is None:
                    raise ToolError(
                        f"Beamfind could not check whether {slot} is locked."
                        " Check the slot at the generator or choose another unlocked slot."
                    )
                if locked:
                    raise ToolError(
                        f"{slot} is locked. Choose an unlocked slot that no channel or"
                        " active modulator uses."
                    )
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

    # Turning on and live changes. The envelope a person approves bounds the
    # turn-on; the cover it leaves bounds every unmarked live write after it.

    def _fixed_live(self) -> str:
        """Each fixed output named live, from the family's own words, each after
        a space; empty for a generator with none."""
        return "".join(f" {line}." for line in self.always_live())

    def _book(self) -> TimerBook:
        """The service timer every turn-on and live change arms. Without it, no
        turn-on and no set_live runs."""
        if self.timer is None:
            raise ToolError(
                "The service timer isn't running for this generator, so no turn-on"
                " and no set_live runs.",
                unit=self.unit.name,
                next_step="Restart the Beamfind service.",
            )
        if self.timer.is_stopped():
            raise self._timer_stopped()
        if problem := self._stop_goes_on():
            raise ToolError(problem, unit=self.unit.name)
        return self.timer

    def _stop_goes_on(self) -> str | None:
        """Why nothing goes on or changes live: an earlier stop could still end it."""
        if not (left := self.timer.stopping()):
            return None
        return (
            f"A stop of {listed(left)} hasn't been read off yet, and Beamfind goes on with"
            f" it, so no output of {self.unit.name} can be turned on or changed live."
            " bench_status says when that's over."
        )

    def _timer_stopped(self) -> ToolError:
        """The refusal while the timer loop is stopped: with nothing to send a
        timed OFF, no turn-on and no set_live runs, whatever the timer. Turning
        off comes first, since bench_restart is refused while an output is on or
        a timer stands."""
        unit = self.unit.name
        return ToolError(
            f"{unit}'s service timer has stopped, so no turn-on and no set_live"
            " runs until the service restarts.",
            unit=unit,
            next_step=(
                f"First turn the outputs off with {unit}_output_off or bench_safe"
                " and check the result. Then restart the service with bench_restart,"
                " which is refused while an output is on or a timer stands."
            ),
        )

    def _timer_problem(self) -> str | None:
        """Why a preview proposes no turn-on or live change: the service timer
        isn't running, its loop has stopped or a stop still goes on."""
        if self.timer is None:
            return "the service timer isn't running: restart Beamfind"
        if self.timer.is_stopped():
            error = self._timer_stopped()
            return f"{error.what} {error.next_step}"
        return self._stop_goes_on()

    @contextmanager
    def _may_be_on(self, sent: list[str]) -> Iterator[None]:
        """Say with a turn-on's error what was sent an ON. Over a network nothing reads
        the outputs again by itself, as recovery does over USB."""
        try:
            yield
        except TransportError as error:
            if sent and self.unit.address is not None:
                way = f"{self.unit.name}_output_off"
                error.add_note(f"{listed(sent)} may be on. Use {way}.")
            raise

    def _plan(self, channels: list[str], timer_s: float | str) -> TimerPlan:
        """The commit's timer, refused once the timer loop has stopped."""
        try:
            return self.timer.plan(channels, timer_s)
        except TimerStopped:
            raise self._timer_stopped() from None

    def _send_on(self, ctx: SequenceContext, channel: str) -> None:
        """The one way the class turns a channel on: only after this call's
        commit, whatever the family's own check."""
        if ctx.op_id is None:
            raise Refused("An output is turned on only after the call's commit.")
        self.send_on(ctx, channel)

    def _cover_book(self) -> CoverBook[Levels]:
        """The generator's covers, made on first use and kept in memory only.
        Each envelope is a signed range of levels."""
        book = self.__dict__.get("_book_of_covers")
        if book is None:
            book = self.__dict__["_book_of_covers"] = CoverBook[Levels](COVER_REASONS)
        return book

    def _covers(self) -> dict[str, Cover[Levels]]:
        return self._cover_book().covers

    def _end_covers(self, channels: Iterable[str] | None = None) -> None:
        """End the covers on ``channels`` (every channel by default): a reading
        that isn't on, a failed read, a lost link or any OFF ends them."""
        self._cover_book().end(channels)

    def _usable_cover(
        self, ctx: SequenceContext, channel: str, arming: object | None
    ) -> tuple[Cover[Levels] | None, str]:
        """This session's cover on ``channel`` if it may still be used, else None
        and why not. A cover that has ended for every session is dropped. With
        no service timer, a cover's deadline counts as passed."""
        timer = self.timer
        return self._cover_book().usable(
            ctx,
            channel,
            arming,
            name=self.unit.name,
            clock=None if timer is None else timer.clock,
        )

    def _shown_covered(
        self,
        ctx: SequenceContext,
        channel: str,
        current: ChannelStatus,
        arming: object | None,
    ) -> ChannelStatus:
        """``current`` with the caller's own cover, while it may still be used."""
        cover = self._usable_cover(ctx, channel, arming)[0]
        if cover is None:
            return current
        return current.model_copy(update={"cover": cover.envelope})

    def _refuse_live(self, channel: str, output: OutputState, why: str) -> NoReturn:
        """No usable cover, or the output isn't on: only a turn-off and the
        display-basis writes reach the channel."""
        unit = self.unit.name
        if output == "on":
            raise ToolError(
                f"{channel} is on and {why}.",
                unit=unit,
                next_step=(
                    f"Preview a change with {unit}_preview_set_live, then use"
                    f" {unit}_set_live for approval. Otherwise use {unit}_output_off."
                ),
            )
        self.require_off(channel, output)
        raise ToolError(f"{channel} is off: nothing live to change.", unit=unit)

    def _require_cover(
        self,
        ctx: SequenceContext,
        channel: str,
        output: OutputState,
        arming: object | None,
    ) -> Cover:
        cover, why = self._usable_cover(ctx, channel, arming)
        if output != "on" or cover is None:
            self._refuse_live(channel, output, why)
        return cover

    def _require_no_external(self, channel: str, current: ChannelStatus) -> None:
        found = [mode for mode, external in current.external_inputs.items() if external]
        unread = [m for m, e in current.external_inputs.items() if e is None]
        if found or unread:
            what = listed([*found, *(f"{m} (unread)" for m in unread)])
            raise ToolError(
                f"{channel} has an external input on or unread: {what}.",
                unit=self.unit.name,
                next_step=(
                    f"Turn {channel} off. Use {self.unit.name}_configure to select"
                    " internal modulation sources and set noise_add to false."
                    f" Check {self.unit.name}_status before retrying."
                ),
            )

    def _show(self, channel: str, bounds: Levels) -> str:
        """A range as a person sees it, at the channel's declared load."""
        row = self._configured_row(self.unit)
        return format_range(row, None, bounds, self.signed_limits(channel).load)

    def _envelope_problem(
        self, channel: str, current: ChannelStatus, envelope: Levels
    ) -> str | None:
        """Why a turn-on's envelope can't be approved: it isn't within the signed
        limits in force, or it doesn't contain the peaks as the generator
        displays them. Bounds included."""
        row = self._configured_row(self.unit)
        limits = self.signed_limits(channel).limits
        if not contains(row, limits, envelope, resolved=True):
            return (
                f"{channel}'s envelope {self._show(channel, envelope)} isn't within the"
                f" limits {self._show(channel, limits)}"
            )
        if not current.within(row, envelope):
            judged = current.judged_peaks(row)
            shown = "unknown" if judged is None else self._show(channel, judged)
            return (
                f"{channel}'s peaks {shown} aren't inside the envelope"
                f" {self._show(channel, envelope)}"
            )
        return None

    def _turn_on_problem(self, channel: str, current: ChannelStatus) -> str | None:
        """Why the preview proposes nothing for ``channel``, naming the way."""
        unit = self.unit.name
        if current.output == "on":
            return f"{channel} is on: {unit}_set_live changes a live signal"
        if current.output != "off":
            if why := self.unknown_because(channel):
                return f"{channel}'s output is unknown. {why}"
            return f"{channel}'s output is unknown: {unit}_status reads it"
        settings = current.settings
        if (why := self.peaks_unknown(settings)) is not None:
            return f"{channel}: {why}"
        if settings["load"] != current.declared_load or settings["unit"] != "Vpp":
            return (
                f"{channel}'s display isn't the declared"
                f" {load_text(current.declared_load)} and Vpp: {unit}_configure with"
                " an empty change sets it back"
            )
        if any(e is not False for e in current.external_inputs.values()):
            return (
                f"{channel} has an external input selected or unreadable. Turn"
                f" {channel} off before using {unit}_configure to select internal"
                f" modulation sources and set noise_add to false. Check {unit}_status."
            )
        if current.judged_peaks(self._configured_row(self.unit)) is None:
            return f"{channel}'s peaks are unknown: {unit}_status reads them"
        return None

    def _checked_grant(
        self, grant: Mapping[str, LevelRange] | None
    ) -> list[str] | None:
        """The notes bench_arm will require for a proposed grant, checked the way
        bench_arm checks it: each channel the generator's, inside its signed
        limits."""
        if grant is None:
            return None
        unit = self.unit.name
        if not grant:
            raise ToolError(
                f"bench_arm would refuse this grant: name at least one channel of"
                f" {unit}.",
                next_step=f"Give a range for {listed(self.unit.limits)}.",
            )
        for channel, bounds in grant.items():
            if channel not in self.unit.limits:
                raise ToolError(
                    f"{unit} has no channel {channel}: a grant names"
                    f" {listed(self.unit.limits)}."
                )
            if problem := outside_limits(bounds, self.ceilings(channel)):
                raise ToolError(
                    f"bench_arm would refuse this grant. {problem}."
                    f" Requested {unit} {' '.join(self.limit_lines(ranges={channel: bounds}))}."
                    f" Bench limits for {unit} {' '.join(self.limit_lines())}.",
                    next_step="Choose a range inside these limits.",
                )
        return self.grant_notes(dict(grant))

    def _session_grant(
        self, call: CallContext
    ) -> tuple[dict[str, Levels], float] | None:
        """This session's grant on this generator, if one is in force: its ranges
        and its seconds left, infinite with no time limit."""
        arming = getattr(call.app, "arming", None)
        session = call.authority.session
        grant = arming.active(session) if arming is not None and session else None
        if grant is None or self.unit.name not in grant.envelope:
            return None
        ranges = {
            ch: Levels(bounds.low, bounds.high)
            for ch, bounds in grant.envelope[self.unit.name].items()
            if isinstance(bounds, LevelRange)
        }
        return ranges, grant.expires_monotonic - call.app.monotonic()

    def _proposed_timer(
        self,
        timer_s: float | str | None,
        grant: tuple[dict[str, Levels], float] | None,
        notes: list[str],
        blocked: list[str],
        tool: str,
    ) -> float | str:
        """The timer a preview proposes: the one asked for, or the default; under
        this session's grant, no longer than its seconds left less a slack, and
        none when the slack leaves no whole second. A grant with no time limit changes
        nothing."""
        proposed: float | str = (
            self.unit.timer_default_s or DEFAULT_TIMER_S if timer_s is None else timer_s
        )
        if grant is None:
            return proposed
        left = grant[1]
        if left == math.inf:
            if proposed == "none":
                notes.append(NO_TIMER_UNDER_GRANT)
            return proposed
        cap = math.floor(left - GRANT_SLACK_S)
        if cap < 1:
            unit = self.unit.name
            blocked.append(
                f"This grant has {math.floor(left)} s left in whole seconds. The"
                f" preview sets aside {GRANT_SLACK_S} s for the next calls, leaving"
                " less than 1 s for a timer. Request a new grant with bench_arm or"
                f" call {unit}_{tool} directly for Claude Code's prompt."
            )
            return proposed
        if proposed == "none" or proposed > cap:
            notes.append(
                f"The preview suggests {cap} s, setting aside {GRANT_SLACK_S} s before"
                " the grant expires. Beamfind checks the time left again before"
                " sending the change."
            )
            return float(cap)
        return proposed

    def _preview_terms(
        self,
        call: CallContext,
        channels: list[str],
        args: PreviewOnArgs | PreviewSetLiveArgs,
        notes: list[str],
        blocked: list[str],
    ) -> tuple[dict[str, Levels], float | str]:
        """Use the grant and its remaining time after the instrument reads."""
        grant = self._session_grant(call)
        if grant is None or any(ch not in grant[0] for ch in channels):
            notes.append(
                "No active grant covers this request. The call goes through"
                " Claude Code's prompt."
            )
            clips = {ch: Levels(r.low, r.high) for ch, r in (args.grant or {}).items()}
            grant = None
        else:
            clips = grant[0]
        tool = "output_on" if isinstance(args, PreviewOnArgs) else "set_live"
        return clips, self._proposed_timer(args.timer_s, grant, notes, blocked, tool)

    def _preview_envelope(
        self,
        channel: str,
        current: ChannelStatus,
        given: LevelRange | None,
        grant: Levels | None,
        blocked: list[str],
        *,
        live: bool = False,
    ) -> Levels | None:
        """Clip automatic and explicit proposals alike, before writing the notes."""
        row = self._configured_row(self.unit)
        limits = self.signed_limits(channel).limits
        if given is None:
            signal = current.judged_peaks(row)
            assert signal is not None
            if not current.within(row, limits):
                unit = self.unit.name
                way = (
                    "Choose a change that keeps them inside, or raise the limits"
                    f" with {unit}_limits_raise."
                    if live
                    else f"Use {unit}_configure while off."
                )
                blocked.append(
                    f"{channel}'s {'new ' if live else ''}peaks"
                    f" {self._show(channel, signal)} aren't inside the limits"
                    f" {self._show(channel, limits)}. {way}"
                )
                return None
            envelope = proposed_envelope(row, signal, [limits])
        else:
            envelope = Levels(given.low, given.high)
        if grant is None:
            return envelope
        clipped = intersect(envelope, grant)
        if clipped is None or not current.within(row, grant):
            blocked.append(
                f"{channel}'s requested signal or envelope falls outside the grant"
                f" {self._show(channel, grant)}. Choose a signal and range inside"
                " the grant, request a new grant with bench_arm or call the tool"
                " directly for Claude Code's prompt."
            )
            return None
        return clipped

    def _preview_on(
        self,
        ctx: SequenceContext,
        call: CallContext,
        channels: list[str],
        args: PreviewOnArgs,
    ) -> PreviewOnResult:
        row = self._configured_row(self.unit)
        self._read_others(ctx, channels)
        currents = {ch: self._channel(ctx, ch) for ch in channels}
        notes: list[str] = []
        blocked: list[str] = []
        if (coupled := self.coupling(ctx)) is not None:
            blocked.append(coupled)
        clips, timer_s = self._preview_terms(call, channels, args, notes, blocked)
        envelopes: dict[str, LevelRange] = {}
        expect: dict[str, str] = {}
        shown: dict[str, Levels | None] = {}
        loads = {}
        for channel, current in currents.items():
            judged = current.judged_peaks(row)
            shown[channel] = judged
            if problem := self._turn_on_problem(channel, current):
                blocked.append(problem)
                continue
            assert judged is not None and current.nominal_peaks is not None
            envelope = self._preview_envelope(
                channel,
                current,
                (args.envelope or {}).get(channel),
                clips.get(channel),
                blocked,
            )
            if envelope is None:
                continue
            if problem := self._envelope_problem(channel, current, envelope):
                blocked.append(
                    f"{problem}. Choose a range containing the peaks within the"
                    " bench limits, or omit envelope and preview again."
                )
                continue
            envelopes[channel] = LevelRange(high=envelope.high, low=envelope.low)
            loads[channel] = current.declared_load
            expect[channel] = describe(
                row, current.settings, current.nominal_peaks, current.declared_load
            )
        if problem := self._timer_problem():
            blocked.append(problem)
        arguments = None
        if not blocked:
            levels = {ch: Levels(e.low, e.high) for ch, e in envelopes.items()}
            arguments = OutputOnArgs(
                channels=channels,
                envelope=envelopes,
                timer_s=timer_s,
                expect=expect,
                notes=self._notes(currents, row, levels, loads, timer_s),
            )
        return PreviewOnResult(
            arguments=arguments, blocked=blocked, peaks=shown, notes=notes
        )

    def _channels_named(self, names: list[str] | None) -> list[str]:
        if not names:
            return list(self.unit.limits)
        unknown = [n for n in names if n not in self.unit.limits]
        if unknown:
            raise ToolError(
                f"{self.unit.name} has no channel {listed(unknown)}. It has"
                f" {listed(self.unit.limits)}."
            )
        if len(set(names)) != len(names):
            raise ToolError("Name each channel once.")
        return list(names)

    def _one_channel(self, name: str | None) -> str:
        if name is None and len(self.unit.limits) == 1:
            return next(iter(self.unit.limits))
        if name not in self.unit.limits:
            raise ToolError(f"Choose a channel from {', '.join(self.unit.limits)}.")
        return name

    @tool(
        name="preview_output_on",
        title="Preview turning on generator outputs",
        effect=Effect.PASSIVE,
    )
    async def preview_output_on(
        self, call: CallContext, args: PreviewOnArgs
    ) -> PreviewOnResult:
        """Preview turning on generator outputs without changing signals or switching any output on.
        Beamfind may release a panel lock when connecting. Copy arguments exactly
        to output_on. Check blocked if no arguments are returned. By default the
        preview adds a margin to the peaks within the bench limits and any
        applicable grant. Supply grant to get the notes for bench_arm."""
        unit = self.unit.name
        channels = self._channels_named(args.channels)
        if args.envelope is not None:
            self._channels_named(list(args.envelope))
        grant_notes = self._checked_grant(args.grant)
        try:
            result = await call.app.workers[unit].submit(
                lambda ctx: self._preview_on(ctx, call, channels, args),
                label=f"{unit}_preview_output_on",
                authority=call.authority,
                writes=False,
                deadline_s=30,
            )
        except OSError as error:
            raise self._link_error(error, "the turn-on preview") from error
        result.grant_notes = grant_notes
        return result

    def _check_copied(
        self, given: list[str], expected: list[str], what: str, tool_name: str
    ) -> None:
        unit = self.unit.name
        mismatch = (
            f"{what} must be these lines, word for word and in this order, which"
            f" the user sees in the prompt: {json.dumps(expected, ensure_ascii=False)}"
        )
        if problem := checked_text_problem(given, expected, mismatch=mismatch):
            raise ToolError(
                problem, unit=unit, next_step=f"Copy them from {unit}_{tool_name}."
            )

    def _output_on(
        self, ctx: SequenceContext, args: OutputOnArgs
    ) -> OutputOnResult | FailedRaise:
        """Read every channel off, set the display basis back, read the whole
        signal, check the envelope and the server's text, commit, record the
        timer and the unknown state, then send ON and read it back. Nothing the
        call asks for is sent before the commit. With ``settle_s`` that wait comes first,
        so nothing read before it counts, and no setting is sent after it."""
        row = self._configured_row(self.unit)
        unit = self.unit.name
        channels = list(args.channels)
        change = ApprovedChange(ctx, self._book())
        sent: list[str] = []
        with (
            change,
            self._may_be_on(sent),
            ctx.report_writes_on_error(),
            self.write_sequence(ctx) as found,
        ):
            if self.settle_s:
                self.sleep(self.settle_s)
            self._read_others(ctx, channels)
            self._require_independent(ctx)
            currents: dict[str, ChannelStatus] = {}
            for channel in channels:
                current = self._channel(ctx, channel)
                self.require_off(channel, current.output)
                if not self.settle_s:
                    current = self.display_basis(ctx, channel, current)
                self.require_off(channel, current.output)
                self.require_basis(current)
                self._require_no_external(channel, current)
                currents[channel] = current
            self._check_errors(ctx)
            envelopes = {
                ch: Levels(args.envelope[ch].low, args.envelope[ch].high)
                for ch in channels
            }
            problems = [
                problem
                for ch in channels
                if (problem := self._envelope_problem(ch, currents[ch], envelopes[ch]))
            ]
            if problems:
                raise ToolError(
                    f"{'; '.join(problems)}. Nothing was turned on.",
                    unit=unit,
                    next_step=(
                        f"Use {unit}_preview_output_on without envelope to check"
                        " the peaks against the bench limits."
                    ),
                )
            loads = {ch: currents[ch].declared_load for ch in channels}
            expect = {
                ch: describe(
                    row,
                    currents[ch].settings,
                    currents[ch].nominal_peaks,
                    loads[ch],
                )
                for ch in channels
            }
            given = [args.expect.get(ch, "") for ch in channels]
            self._check_copied(
                given,
                [expect[ch] for ch in channels],
                "expect",
                "preview_output_on",
            )
            notes = self._notes(currents, row, envelopes, loads, args.timer_s)
            self._check_copied(args.notes, notes, "notes", "preview_output_on")
            self._require_shown(ctx, currents, "output_on")
            identity = ctx.unit.identity
            assert identity is not None
            # The one clock reading: the obligation's deadline, the cover's
            # and the stop line before ON.
            plan = self._plan(channels, args.timer_s)
            detail = {
                "channels": channels,
                "envelope": {
                    ch: {"high": e.high, "low": e.low} for ch, e in envelopes.items()
                },
                "load": loads,
                "expect": expect,
                "timer_s": args.timer_s,
                "serial": self.unit.known_as,
            }
            values = {
                ch: LevelRange(high=e.high, low=e.low) for ch, e in envelopes.items()
            }
            change.commit(plan, detail, values)
            # Until read on, each channel is unknown.
            self._record(ctx, dict.fromkeys(channels, "unknown"))
            readings: dict[str, OutputState] = {}
            for channel in channels:
                if stop := change.stop_line(*TIMER_GONE):
                    break
                sent.append(channel)
                try:
                    self._send_on(ctx, channel)
                except NotSent as error:  # the port or the adapter refused it
                    sent.remove(channel)
                    stop = f"{error}."
                    break
                # Read before the next one, which goes out only if this one came on.
                readings[channel] = self.output_now(ctx, channel)
                if readings[channel] != "on":
                    stop = f"{channel} didn't read on after its ON."
                    break
            timed_out = stop in TIMER_GONE  # any other reason is a sentence of its own
            if not sent:
                reason = f"{stop} before ON was sent" if timed_out else stop
                change.outcome("failed", {"reason": reason})
                return FailedRaise(
                    ToolError(
                        f"{reason.capitalize()}, so nothing was turned on."
                        if timed_out
                        else f"Nothing was turned on. {reason}",
                        unit=unit,
                        next_step=self._timer_stopped().next_step
                        if self.timer.is_stopped()
                        else f"{unit}_preview_output_on proposes a new call.",
                    )
                )
            for channel in channels:
                if channel not in readings:
                    readings[channel] = self.output_now(ctx, channel)
            on = [ch for ch in sent if readings[ch] == "on"]
            status = "done" if on == channels else "unknown"
            change.outcome(status, {"outputs": readings})
            for channel in on:
                self._covers()[channel] = change.cover(channel, envelopes[channel])
            ctx.unit.turned_on_by = {
                **ctx.unit.turned_on_by,
                **dict.fromkeys(on, change.op_id),
            }
            for channel in channels:
                if channel not in sent:
                    why = f"{stop} first" if timed_out else stop
                    ctx.note(f"{channel} wasn't turned on: {why}")
                elif readings[channel] != "on":
                    ctx.note(
                        f"{channel} reads {readings[channel]} after ON;"
                        f" {self.stop_failed()}"
                    )
            return OutputOnResult(
                op_id=change.op_id,
                outputs=readings,
                envelope=args.envelope,
                timer_s=args.timer_s,
                deadline=clock_text(plan.deadline_wall),
                notes=[*found, *self._rests({ch: currents[ch] for ch in on})],
            )

    @tool(
        name="output_on",
        title="Turn on generator outputs",
        effect=Effect.ENERGIZE,
    )
    async def output_on(self, call: CallContext, args: OutputOnArgs) -> OutputOnResult:
        """Beamfind can turn on one or more generator outputs and set or remove the automatic shutoff timer.
        This session can then change the signal within the approved voltage range without asking.
        Pass preview_output_on's arguments exactly. The envelope must contain the
        peaks and lie within the limits. Each channel must read off. Beamfind
        starts any timer before sending the turn-on. At the deadline it tries
        to turn the output off. The output can stay on. Check each reading."""
        unit = self.unit.name
        channels = self._channels_named(args.channels)
        if set(args.envelope) != set(channels) or set(args.expect) != set(channels):
            raise ToolError(
                f"Give envelope and expect for exactly {listed(channels)}.",
                unit=unit,
                next_step=f"Copy them from {unit}_preview_output_on.",
            )
        try:
            result = await call.app.workers[unit].submit(
                lambda ctx: self._output_on(ctx, args),
                label=f"{unit}_output_on",
                authority=call.authority,
                writes=True,
                deadline_s=30 + 5 * len(channels),
            )
        except OSError as error:
            raise self._link_error(error, "the turn-on") from error
        return settled(result)

    # Live writes

    def _live_order(
        self,
        current: ChannelStatus,
        changes: dict[str, Setting],
        bound: Levels,
    ) -> list[str] | None:
        """Keep every state inside the bound in an order the family accepts."""
        row = self._configured_row(self.unit)
        return level_order(row, current, changes, bound, self.setting_order)

    def _live_writes(
        self,
        ctx: SequenceContext,
        channel: str,
        changes: dict[str, Setting],
        order: list[str],
        current: ChannelStatus,
        bound: Levels,
        stop: Callable[[], str | None],
        sent: list[str],
    ) -> tuple[ChannelStatus, set[str]]:
        """Write ``order`` to a live channel. Before each write the next state is
        predicted from the latest reading and must lie inside ``bound``; after
        each, the channel is read back and must read on, as asked, inside
        ``bound``, with no setting the write wasn't expected to move. Anything else
        stops the call before the next write. ``sent`` collects each write as it
        goes out."""
        row = self._configured_row(self.unit)
        unit = self.unit.name
        side_effects: set[str] = set()
        shown = self._show(channel, bound)
        for name in order:
            value = changes[name]
            if why := stop():
                stopped = self.timer is not None and self.timer.is_stopped()
                raise ToolError(
                    f"{why.rstrip('.')}, so {name} wasn't sent.",
                    unit=unit,
                    next_step=self._timer_stopped().next_step
                    if stopped
                    else f"Check {unit}_status.",
                )
            if not predict(row, current, {name: value}).within(row, bound):
                raise ToolError(
                    f"From {channel}'s latest reading, {name} would leave {shown},"
                    " so it wasn't sent.",
                    unit=unit,
                    next_step=f"Check {unit}_status.",
                )
            if value is True:
                self.require_internal(current, name)
            ctx.check_cancelled()
            previous = current
            self._forget(ctx, channel)
            sent.append(name)
            try:
                expected = self.write_setting(
                    ctx, channel, name, value, previous.settings
                )
            except NotSent:  # the port or the adapter refused it
                sent.pop()
                raise
            self._check_errors(ctx)
            current = self._channel(ctx, channel)
            self._require_no_external(channel, current)
            # A change to an unreadable reply also breaks the prediction.
            moved = {
                key
                for key, old in previous.settings.items()
                if key != name and current.settings.get(key) != old
            }
            # An endpoint write keeps the other end, which the generator shows
            # again from its new rounded pair: each reading of that end can lie
            # from the level kept by its display error, so the two readings may
            # differ by both errors together, and anything more is unexplained.
            other = {"high": "low", "low": "high"}.get(name)
            if other is not None:
                expected = expected - {other}
                if self._ticked(other, previous.settings, current.settings):
                    expected.add(other)
            side_effects |= moved & expected
            unexpected = moved - expected
            problem = None
            if current.output != "on":
                problem = f"{channel} read {current.output} after {name}"
            elif current.settings.get(name) is None or not self.setting_matches(
                name, value, current.settings
            ):
                problem = (
                    f"{name} did not read back as requested: sent {value!r}, read"
                    f" {current.settings.get(name)!r}"
                )
            elif other is not None and current.settings.get(other) is None:
                problem = f"{channel}'s {other} end read unknown after {name}"
            elif not current.within(row, bound):
                judged = current.judged_peaks(row)
                read = "unknown" if judged is None else self._show(channel, judged)
                problem = f"{channel}'s peaks read {read} after {name}, outside {shown}"
            elif current.instrument_limits != previous.instrument_limits:
                problem = f"{channel}'s instrument limits changed after {name}"
            elif unexpected:
                problem = (
                    f"{listed(sorted(unexpected))} moved unexpectedly after {name}"
                )
            elif later := self.moved_since(
                {n: changes[n] for n in sent}, current.settings
            ):
                problem = " ".join(later).removesuffix(".")
            if problem is not None:
                raise ToolError(
                    f"{problem}. Nothing more was sent.",
                    unit=unit,
                    next_step=f"Check {unit}_status.",
                )
        return current, side_effects

    def _ticked(self, name: str, before: Settings, after: Settings) -> bool:
        """Whether ``name`` read after a write differs from its earlier reading
        by at most the two readings' display errors together."""
        old, new = before.get(name), after.get(name)
        if not isinstance(old, int | float) or not isinstance(new, int | float):
            return False
        first, second = (
            self.display_error(name, before),
            self.display_error(name, after),
        )
        if first is None or second is None:
            return False
        return abs(Decimal(str(new)) - Decimal(str(old))) <= first + second

    def _live_start(
        self, ctx: SequenceContext, channel: str, before: ChannelStatus
    ) -> ChannelStatus:
        """A live write starts from the present signal: the display basis set
        back and verified, every peak known and no external input on."""
        current = self.display_basis(ctx, channel, before)
        self.require_basis(current)
        self._require_no_external(channel, current)
        return current

    def _covered_bound(
        self, channel: str, cover: Cover, current: ChannelStatus
    ) -> Levels:
        """The cover and the limits in force, which the present signal must lie
        inside before any unmarked live write."""
        row = self._configured_row(self.unit)
        unit = self.unit.name
        limits = self.signed_limits(channel).limits
        bound = intersect(cover.envelope, limits)
        if bound is None or not current.within(row, bound):
            judged = current.judged_peaks(row)
            read = "unknown" if judged is None else self._show(channel, judged)
            raise ToolError(
                f"{channel}'s present peaks, {read}, do not fit both the approved range"
                f" {self._show(channel, cover.envelope)} and the limits"
                f" {self._show(channel, limits)}.",
                unit=unit,
                next_step=(
                    f"Check {unit}_status. For a live change within the bench limits,"
                    f" give {unit}_preview_set_live the settings you want and use"
                    f" {unit}_set_live for approval. Otherwise turn {channel} off,"
                    " configure it and preview a new turn-on."
                ),
            )
        return bound

    def _live_configure(
        self,
        ctx: SequenceContext,
        channel: str,
        changes: dict[str, Setting],
        before: ChannelStatus,
        found: list[str],
        arming: object | None,
    ) -> ConfigureResult:
        """An unmarked change to a live channel, under this session's cover."""
        unit = self.unit.name
        cover = self._require_cover(ctx, channel, before.output, arming)
        current = self._live_start(ctx, channel, before)
        bound = self._covered_bound(channel, cover, current)
        shown_before = self._shown_covered(ctx, channel, before, arming)
        self._require_live(channel, changes, current)
        self.require_range(changes, current)
        order = self._live_order(current, changes, bound)
        if order is None:
            raise ToolError(
                f"Beamfind cannot make these changes one at a time within"
                f" {channel}'s approved range and bench limits"
                f" ({self._show(channel, bound)}).",
                unit=unit,
                next_step=(
                    f"Use {unit}_set_live, or turn the output off with"
                    f" {unit}_output_off, configure it, then preview the next"
                    f" turn-on with {unit}_preview_output_on."
                ),
            )

        def stop() -> str | None:
            # The cover is checked again before each write: its deadline or
            # grant may end between them.
            why = self._usable_cover(ctx, channel, arming)[1]
            return why or None

        sent: list[str] = []
        after, side_effects = self._live_writes(
            ctx, channel, changes, order, current, bound, stop, sent
        )
        return ConfigureResult(
            channel=channel,
            before=shown_before,
            after=self._shown_covered(ctx, channel, after, arming),
            side_effects=sorted(side_effects),
            unexpected=[],
            notes=[
                *found,
                f"Sent and verified {', '.join(sent)} on {channel} within this session's approved range.",
            ],
        )

    def _armed_range(
        self, ctx: SequenceContext, channel: str, arming: object | None
    ) -> Levels:
        """The range of the grant an armed call runs under, on ``channel``."""
        active = getattr(arming, "active", None)
        grant = active(ctx.authority.session) if active is not None else None
        if grant is None or grant.id != ctx.authority.grant_id:
            raise ToolError(
                "The arming grant for this call has ended.",
                unit=self.unit.name,
                next_step=(
                    f"Request a new grant covering {channel} with bench_arm or"
                    f" call {self.unit.name}_set_live directly for approval."
                ),
            )
        bounds = grant.envelope.get(self.unit.name, {}).get(channel)
        if not isinstance(bounds, LevelRange):
            raise ToolError(
                f"The grant has no voltage range for {channel}.",
                unit=self.unit.name,
                next_step=(
                    f"Request a new grant covering {channel} with bench_arm or"
                    f" call {self.unit.name}_set_live directly for approval."
                ),
            )
        return Levels(bounds.low, bounds.high)

    def _set_live_plan(
        self,
        channel: str,
        change: dict[str, Setting],
        current: ChannelStatus,
        envelope: Levels,
        grant: Levels | None,
    ) -> tuple[list[str], Levels]:
        """The order of a live change's writes and the bound every state they
        leave lies inside: the hull of the present peaks and the new envelope,
        within the limits and under a grant also the grant, so a write may bring
        an outside signal straight inside but never leave one outside. Refuses a
        new envelope outside the limits or not containing the new peaks."""
        self._require_live(channel, change, current)
        self._require_frequency(change, current.settings)
        self.require_range(change, current)
        row = self._configured_row(self.unit)
        unit = self.unit.name
        limits = self.signed_limits(channel).limits
        if not contains(row, limits, envelope, resolved=True):
            raise ToolError(
                f"The new envelope for {channel} {self._show(channel, envelope)} isn't within the"
                f" limits {self._show(channel, limits)}.",
                unit=unit,
                next_step=f"Omit envelope and use {unit}_preview_set_live again to check"
                " the requested change against the bench limits.",
            )
        predicted = predict(row, current, change)
        if not predicted.within(row, envelope):
            new = predicted.judged_peaks(row)
            shown = "unknown" if new is None else self._show(channel, new)
            raise ToolError(
                f"The new peaks for {channel}, {shown}, aren't inside the new envelope"
                f" {self._show(channel, envelope)}.",
                unit=unit,
                next_step=f"Omit envelope and use {unit}_preview_set_live again to check"
                " the requested change against the bench limits.",
            )
        judged = current.judged_peaks(row)
        assert judged is not None
        # Clipped to the limits: a present reading may lie up to half a display
        # step past them, and a bound built on it must not pass that on, or the
        # next reading would get a second half step.
        bound = intersect(
            hull(judged, envelope), limits, *([] if grant is None else [grant])
        )
        order = None if bound is None else self._live_order(current, change, bound)
        if order is None or bound is None:
            inside = "nothing" if bound is None else self._show(channel, bound)
            what = (
                "the range spanning the starting peaks and the new envelope, within the bench limits and grant"
                if grant is not None
                else "the range spanning the starting peaks and the new envelope, within the bench limits"
            )
            raise ToolError(
                f"Beamfind cannot make these changes one at a time on {channel}"
                f" within {what}. The resulting range is {inside}.",
                unit=unit,
                next_step=(
                    f"Turn the output off with {unit}_output_off, configure it, then"
                    f" preview the next turn-on with {unit}_preview_output_on"
                    + (
                        f", or call {unit}_set_live directly for the user's approval."
                        if grant is not None
                        else "."
                    )
                ),
            )
        return order, bound

    def _require_on(self, channel: str, output: OutputState) -> None:
        if output != "on":
            unit = self.unit.name
            way = "output_on" if output == "off" else "status"
            raise ToolError(f"{channel} is {output}. Use {unit}_{way}.", unit=unit)

    def _set_live(
        self,
        ctx: SequenceContext,
        channel: str,
        args: SetLiveArgs,
        change: dict[str, Setting],
        arming: object | None,
    ) -> SetLiveResult | FailedRaise:
        """Read the channel on, set the display basis back, check ``before``, the
        notes and the new envelope, choose an order, commit, record the new
        timer, then write each setting and read it back. Never sends ON."""
        approved = ApprovedChange(ctx, self._book())
        row = self._configured_row(self.unit)
        unit = self.unit.name
        sent: list[str] = []
        try:
            with (
                approved,
                ctx.report_writes_on_error(),
                self.write_sequence(ctx) as found,
            ):
                self._read_others(ctx, [channel])
                self._require_independent(ctx)
                before = self._channel(ctx, channel)
                self._require_on(channel, before.output)
                shown_before = self._shown_covered(ctx, channel, before, arming)
                current = self._live_start(ctx, channel, before)
                # The display repair read the output again: still on, or the
                # change stops here, before its commit.
                self._require_on(channel, current.output)
                load = current.declared_load
                assert current.nominal_peaks is not None
                text = describe(row, current.settings, current.nominal_peaks, load)
                if problem := checked_text_problem(
                    [args.before],
                    [text],
                    mismatch=f"{channel} now reads: {text}",
                ):
                    raise ToolError(
                        f"before doesn't match a fresh reading. {problem}",
                        unit=unit,
                        next_step=f"{unit}_preview_set_live prepares it again.",
                    )
                envelope = Levels(args.envelope.low, args.envelope.high)
                terms = {channel: current}, row, {channel: envelope}, {channel: load}
                notes = self._notes(*terms, args.timer_s, change=True)
                self._check_copied(args.notes, notes, "notes", "preview_set_live")
                self._require_shown(ctx, {channel: current}, "set_live")
                grant = (
                    self._armed_range(ctx, channel, arming)
                    if ctx.authority.route == "arming"
                    else None
                )
                order, bound = self._set_live_plan(
                    channel, change, current, envelope, grant
                )
                self._check_errors(ctx)
                identity = ctx.unit.identity
                assert identity is not None
                plan = self._plan([channel], args.timer_s)
                detail = {
                    "channels": [channel],
                    "before": text,
                    "change": change,
                    "envelope": {channel: {"high": envelope.high, "low": envelope.low}},
                    "load": {channel: load},
                    "timer_s": args.timer_s,
                    "serial": self.unit.known_as,
                }
                values = {channel: LevelRange(high=envelope.high, low=envelope.low)}
                approved.commit(plan, detail, values)

                def stop() -> str:
                    return approved.stop_line(
                        "the change's timer deadline has passed",
                        "the service timer has stopped",
                    )

                try:
                    after, _ = self._live_writes(
                        ctx, channel, change, order, current, bound, stop, sent
                    )
                except (ToolError, NotSent) as error:
                    if sent:
                        raise
                    # Nothing of the change went out: it changed nothing, and any
                    # cover stands as it was.
                    approved.outcome("failed", {"reason": str(error)})
                    if isinstance(error, NotSent):
                        error = ToolError(
                            f"Nothing was changed. {error}.",
                            unit=unit,
                            next_step=f"Check {unit}_status.",
                        )
                    return FailedRaise(error)
                if not after.within(row, envelope):
                    # The hull can include a starting peak outside the new
                    # envelope. Keep the earlier cover and timer on a miss.
                    reason = (
                        f"{channel}'s final peaks are outside the new envelope"
                        f" {self._show(channel, envelope)} after sending {', '.join(sent)}."
                        " The result is uncertain."
                    )
                    approved.outcome("unknown", {"reason": reason, "sent": sent})
                    return FailedRaise(
                        ToolError(reason, unit=unit, next_step=f"Check {unit}_status.")
                    )
                approved.outcome("done", {"sent": sent})
                self._covers()[channel] = approved.cover(channel, envelope)
                op_id = approved.op_id
                ctx.unit.turned_on_by = {**ctx.unit.turned_on_by, channel: op_id}
                result = SetLiveResult(
                    op_id=op_id,
                    channel=channel,
                    sent=sent,
                    envelope=args.envelope,
                    timer_s=args.timer_s,
                    deadline=clock_text(plan.deadline_wall),
                    before=shown_before,
                    after=self._shown_covered(ctx, channel, after, arming),
                    notes=list(found),
                )
            # The timer this change replaces stood until the change settled, just now.
            # So the result shows the timer as it stands after: the new deadline, or
            # none, not the earlier one it replaced.
            timer = self.timer.view(channel)
            return result.model_copy(
                update={"after": result.after.model_copy(update={"timer": timer})}
            )
        except BaseException:
            if sent:
                # What was sent isn't established: no unmarked live
                # authority until a read does.
                self._end_covers([channel])
            raise

    @tool(
        name="set_live",
        title="Change the generator's live signal",
        effect=Effect.ENERGIZE,
    )
    async def set_live(self, call: CallContext, args: SetLiveArgs) -> SetLiveResult:
        """Change the generator's signal while its output is on and set or remove its shutoff timer.
        This session can then change the signal within the approved voltage range without asking again.
        Copy preview_set_live's arguments exactly. The channel must read on.
        Each step must fit both the bench limits and the range spanning the
        starting peaks and the new approved range. An armed call must also fit
        its grant. This never switches the output on. Success replaces the timer."""
        unit = self.unit.name
        channel = self._one_channel(args.channel)
        change = self._checked_change(call, args.change)
        try:
            result = await call.app.workers[unit].submit(
                lambda ctx: self._set_live(
                    ctx, channel, args, change, getattr(call.app, "arming", None)
                ),
                label=f"{unit}_set_live",
                authority=call.authority,
                writes=True,
                deadline_s=30 + 2 * len(change),
            )
        except OSError as error:
            raise self._link_error(error, "the live change") from error
        return settled(result)

    def _checked_change(
        self, call: CallContext, change: SignalChange
    ) -> dict[str, Setting]:
        changes = change.model_dump(exclude_none=True)
        if not changes:
            raise ToolError("Give at least one setting to change.")
        unit = self.unit.name
        return {
            name: self.check_setting(call.app.catalogs[unit], name, value)
            for name, value in changes.items()
        }

    def _preview_set_live(
        self,
        ctx: SequenceContext,
        call: CallContext,
        channel: str,
        change: dict[str, Setting],
        args: PreviewSetLiveArgs,
    ) -> PreviewSetLiveResult:
        row = self._configured_row(self.unit)
        unit = self.unit.name
        self._read_others(ctx, [channel])
        current = self._channel(ctx, channel)
        notes: list[str] = []
        blocked: list[str] = []
        if (coupled := self.coupling(ctx)) is not None:
            blocked.append(coupled)
        clips, timer_s = self._preview_terms(call, [channel], args, notes, blocked)
        clip = clips.get(channel)
        new = None
        arguments = None
        if current.output != "on":
            way = "output_on" if current.output == "off" else "status"
            blocked.append(f"{channel} is {current.output}: use {unit}_{way}")
        elif problem := self._turn_on_problem(
            channel, current.model_copy(update={"output": "off"})
        ):
            blocked.append(problem)
        else:
            assert current.nominal_peaks is not None
            load = current.declared_load
            predicted = predict(row, current, change)
            new = predicted.judged_peaks(row)
            if new is None:
                envelope = None
                blocked.append(
                    f"Beamfind cannot predict {channel}'s new peaks. Compare the"
                    f" requested levels with {unit}_status, or turn {channel} off"
                    f" and use {unit}_configure first."
                )
            else:
                envelope = self._preview_envelope(
                    channel, predicted, args.envelope, clip, blocked, live=True
                )
            if envelope is not None:
                try:
                    self._set_live_plan(channel, change, current, envelope, clip)
                except ToolError as error:
                    blocked.append(
                        "\n".join(error.lines(instrument=self.instrument_label))
                    )
            if problem := self._timer_problem():
                blocked.append(problem)
            if not blocked and envelope is not None:
                terms = {channel: current}, row, {channel: envelope}, {channel: load}
                arguments = SetLiveArgs(
                    channel=channel,
                    change=SignalChange.model_validate(change),
                    before=describe(row, current.settings, current.nominal_peaks, load),
                    envelope=LevelRange(high=envelope.high, low=envelope.low),
                    timer_s=timer_s,
                    notes=self._notes(*terms, timer_s, change=True),
                )
        return PreviewSetLiveResult(
            arguments=arguments, blocked=blocked, peaks=new, notes=notes
        )

    @tool(
        name="preview_set_live",
        title="Preview a change to the generator's live signal",
        effect=Effect.PASSIVE,
    )
    async def preview_set_live(
        self, call: CallContext, args: PreviewSetLiveArgs
    ) -> PreviewSetLiveResult:
        """Preview a live generator change without changing the signal or turning the output on.
        Beamfind may release a panel lock when connecting. Copy arguments exactly
        to set_live. Check blocked if no arguments are returned. Supply grant to
        get the notes for bench_arm."""
        unit = self.unit.name
        channel = self._one_channel(args.channel)
        change = self._checked_change(call, args.change)
        grant_notes = self._checked_grant(args.grant)
        try:
            result = await call.app.workers[unit].submit(
                lambda ctx: self._preview_set_live(ctx, call, channel, change, args),
                label=f"{unit}_preview_set_live",
                authority=call.authority,
                writes=False,
                deadline_s=30,
            )
        except OSError as error:
            raise self._link_error(error, "the live change preview") from error
        result.grant_notes = grant_notes
        return result

    def _trigger(
        self, ctx: SequenceContext, channel: str, arming: object | None
    ) -> TriggerResult:
        """A manual trigger is judged as a live write: on a live channel only
        under this session's cover, from a signal inside it."""
        with ctx.report_writes_on_error(), self.write_sequence(ctx) as found:
            self._read_others(ctx, [channel])
            self._require_independent(ctx)
            before = self._channel(ctx, channel)
            if before.output != "off":
                cover = self._require_cover(ctx, channel, before.output, arming)
                current = self._live_start(ctx, channel, before)
                self._covered_bound(channel, cover, current)
                # The repair and full reread may have outlasted the cover
                # or ended it with an off or unknown output reading.
                self._require_cover(ctx, channel, current.output, arming)
            ctx.check_cancelled()
            self._forget(ctx, channel)
            self.send_trigger(ctx, channel)
            self._check_errors(ctx)
            return TriggerResult(
                channel=channel, output=self.output_now(ctx, channel), notes=found
            )

    @tool(name="trigger", title="Trigger the generator", effect=Effect.CONFIGURE)
    async def trigger(self, call: CallContext, args: TriggerArgs) -> TriggerResult:
        """Send the generator a trigger for a burst or sweep.
        While live, the signal must fit this session's approved range and the current bench limits."""
        unit = self.unit.name
        channel = self._one_channel(args.channel)
        arming = getattr(call.app, "arming", None)
        try:
            return await call.app.workers[unit].submit(
                lambda ctx: self._trigger(ctx, channel, arming),
                label=f"{unit}_trigger",
                authority=call.authority,
                writes=True,
                deadline_s=30,
            )
        except OSError as error:
            raise self._link_error(error, "the trigger") from error

    def _lower_policies(self, limits: LimitTables) -> tuple[LimitTables, LimitTables]:
        return lower_policies(self, limits, LIMITS_WORDS)

    def _lower(
        self, ctx: SequenceContext, call: CallContext, args: LowerArgs
    ) -> LimitsResult:
        unit = self.unit.name
        row = self._configured_row(self.unit)

        def read() -> tuple[LimitTables, LimitTables, str]:
            before, after = self._lower_policies(args.limits)
            change = format_change(row, unit, before, after)
            self._read_others(ctx, after)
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
            return before, after, change

        return lower_limits(ctx, call, read, result=LimitsResult)

    @tool(
        name="limits_lower",
        title="Tighten generator voltage limits",
        effect=Effect.CONFIGURE,
    )
    async def limits_lower(self, call: CallContext, args: LowerArgs) -> LimitsResult:
        """Narrow the generator's voltage range and cancel temporary approvals from bench_arm that cover it.
        This updates the bench file and running service on the lab machine.
        Give only the changed bounds per channel. Decrease high or increase low
        in volts at the declared load. Unless the output reads off, its peaks
        must fit the new limits."""
        unit = self.unit.name
        return await call.app.workers[unit].submit(
            lambda ctx: self._lower(ctx, call, args),
            label=f"{unit}_limits_lower",
            authority=call.authority,
            writes=True,
            outlives_stops=True,
            deadline_s=30,
        )

    def _check_load_change(self, outputs: dict[str, OutputState]) -> None:
        problems = [
            f"{ch} is {state}" for ch, state in outputs.items() if state != "off"
        ]
        if problems:
            raise ToolError(
                "Every switchable output must read off to change the load. "
                + ", ".join(problems),
                next_step=(
                    f"Use {self.unit.name}_output_off and verify off with"
                    f" {self.unit.name}_status.{self._fixed_live()}"
                ),
            )

    def _raise(
        self, ctx: SequenceContext, call: CallContext, args: RaiseArgs
    ) -> LimitsResult | FailedRaise:
        unit = self.unit.name

        def check(before: LimitTables, after: LimitTables) -> CheckedRaise:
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

            def recheck() -> str | None:
                self.identify(ctx)
                outputs = self._read_outputs(ctx)
                if before != {ch: self.policy(ch) for ch in self.unit.limits}:
                    return (
                        f"Current limits for {unit} {' '.join(self.limit_lines())}."
                        " The limits changed while Beamfind was checking this call."
                        f" Read {unit}_status with the proposed settings again."
                    )
                if load_changed:
                    self._check_load_change(outputs)
                return None

            return CheckedRaise(
                change, recheck, "load changed" if load_changed else None
            )

        tables = args.before, args.after
        return raise_limits(
            self, ctx, call, tables, LIMITS_WORDS, check, result=LimitsResult
        )

    @tool(
        name="limits_raise",
        title="Widen generator voltage limits or change the assumed load",
        effect=Effect.ENERGIZE,
        armable=False,
    )
    async def limits_raise(self, call: CallContext, args: RaiseArgs) -> LimitsResult:
        """Loosen the generator's voltage limits in the bench file, or change the load Beamfind assumes.
        Changes apply at once. A load change ends all temporary approvals
        from bench_arm that cover this generator.
        Beamfind saves the changes in the bench file and updates the running
        service on the lab machine.
        Give high, low and load for each channel in before and after. Copy change
        exactly from status with the proposed after. A load change requires every
        switchable output to read off.
        Tighten bounds separately. Each raise needs prompt approval."""
        unit = self.unit.name
        result = await call.app.workers[unit].submit(
            lambda ctx: self._raise(ctx, call, args),
            label=f"{unit}_limits_raise",
            authority=call.authority,
            writes=True,
            deadline_s=30,
        )
        return settled(result)
