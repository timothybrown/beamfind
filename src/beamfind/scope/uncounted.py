"""A scope that doesn't count its records (``UncountedScope``), such as Rigol's DS1000Z.

Nothing that such a scope answers shows that a record is new. So this type reads what is
on the screen, and says each time that its age and its trigger aren't known.

- **Units.** A channel can be in amps or watts, and inverted. ``ChannelSettings`` calls
  everything volts, so the results here have fields of their own, and ``unit`` and
  ``inverted`` stand beside the numbers.
- **Settings.** ``configure`` reads everything, has the family check the request
  (``problem``), writes, then reads everything again. A setting that didn't become what
  was asked is an error with both values, and the result names every other setting that
  changed. A range can hang on what the call itself changes, so what is sent last is
  checked again just before.
- **The screen.** ``waveform_read`` gives the points of the screen, with the numbers that
  the scope gives with them. It raises ``Turned`` if those changed meanwhile, since the
  volts or the times would then be wrong.
"""

import dataclasses
from abc import ABCMeta, abstractmethod
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, PrivateAttr, StrictBool, StrictInt
from pydantic.json_schema import SkipJsonSchema

from beamfind.config import ConfigError, UnitConfig
from beamfind.effects import Effect
from beamfind.instruments.base import (
    CallContext,
    ToolError,
    ToolInput,
    ToolResult,
    check_hooks,
    check_kept,
    equipment_class,
    own_methods,
    tool,
)
from beamfind.scope.capture import _distinct
from beamfind.scope.captures import CaptureStaging, CaptureStore
from beamfind.scope.configure import ConfigureOut, Number, Setting
from beamfind.scope.driver import (
    ScopeDriver,
    ScopeModelRow,
    ScreenshotArgs,
    ScreenshotOut,
    StatusArgs,
    check_record_hooks,
)
from beamfind.scope.summary import channel_summary
from beamfind.scope.types import (
    AcquisitionChange,
    Channel,
    ChannelChange,
    ChannelSettings,
    TimebaseChange,
    TriggerChange,
    TriggerSettings,
    TriggerState,
)
from beamfind.scope.waveform import Waveform
from beamfind.stores import StoreRefused
from beamfind.words import listed
from beamfind.workers import Health, SequenceContext

INSTRUCTIONS_PARAGRAPH = """\
Scopes that don't count their recordings:
- <instrument>_capture only reads what's on the screen. When that was recorded, and what \
triggered it, isn't known.
- Beamfind never clears a scope. If one stops answering, do what the refusal says.
"""
# How long to wait for the scope's status to follow a run or a stop. Another make showed
# its old state for 1.4 s.
FOLLOWS_S = 2.0
SCREEN_S = 60.0
AGE = (
    "This was read from the screen. How old it is and what triggered it aren't known."
    " Each channel is the points of the screen, not the scope's own samples."
)

type Value = bool | int | float | str


class Turned(ToolError):
    """The numbers that go with a channel's points changed, or don't fit its settings."""


@dataclass(frozen=True)
class ChannelDetails:
    """What ``ChannelSettings`` has no field for. None: not read. ``unit`` is "V", "A",
    "W" or "unknown", which is what the scope itself can say."""

    unit: str | None = None
    inverted: bool | None = None
    fine_scale: bool | None = None


@dataclass(frozen=True)
class ScopeDetails:
    """What the shared settings have no field for. None: not read, or it doesn't apply to
    this trigger."""

    sample_rate_hz: float | None = None
    time_mode: str | None = None  # "yt", "xy" or "roll"
    zoom: bool | None = None
    trigger_coupling: str | None = None
    noise_reject: bool | None = None
    trigger_position: int | None = None


# What a call may ask


class ChannelIn(ToolInput):
    enabled: StrictBool | None = None
    probe_ratio: Number | None = Field(None, gt=0)
    scale_per_div: Number | None = Field(None, gt=0)
    offset: Number | None = None
    coupling: Literal["ac", "dc", "gnd"] | None = None
    bandwidth_limit: Literal["20mhz", "full"] | None = None


class TimebaseIn(ToolInput):
    seconds_per_div: Number | None = Field(None, gt=0)
    record_length: StrictInt | Literal["auto"] | None = None
    offset_s: Number | None = None


class TriggerIn(ToolInput):
    source: Channel | Literal["line"] | None = None
    slope: Literal["rising", "falling", "either"] | None = None
    level: Number | None = None
    holdoff_s: Number | None = Field(None, gt=0)
    mode: Literal["auto", "normal"] | None = None


class AcquisitionIn(ToolInput):
    mode: Literal["sample", "peak", "high_resolution"] | None = None


class SettingsIn(ToolInput):
    channels: dict[Channel, ChannelIn] = Field(default_factory=dict)
    timebase: TimebaseIn = TimebaseIn()
    trigger: TriggerIn = TriggerIn()
    acquisition: AcquisitionIn = AcquisitionIn()
    run: StrictBool | None = None

    def asked(self) -> dict[str, Value]:
        """Each setting asked for, by the names that ``ScreenStatus.flat`` has."""
        found = _flat(self, exclude_none=True)
        return found if self.run is None else found | {"running": self.run}


class ScreenIn(ToolInput):
    record: Literal["on_screen"]
    channels: Annotated[list[Channel], Field(min_length=1)] | None = None


# What a result says


class ChannelOut(BaseModel):
    enabled: bool | None
    unit: str | None
    inverted: bool | None
    scale_per_div: float | None
    fine_scale: bool | None
    offset: float | None
    coupling: str | None
    probe_ratio: float | None
    bandwidth_limit: str | float | None


class TimebaseOut(BaseModel):
    seconds_per_div: float | None
    offset_s: float | None
    record_length: int | str | None
    sample_rate_hz: float | None
    mode: str | None
    zoom: bool | None


class TriggerOut(BaseModel):
    type: str | None
    mode: str | None
    source: str | None
    slope: str | None
    level: float | None
    level_unit: str | None
    coupling: str | None
    noise_reject: bool | None
    holdoff_s: float | None
    position: int | None


class AcquisitionOut(BaseModel):
    mode: str | None
    averages: int | None


class ScreenStatus(ToolResult):
    _generation: int = PrivateAttr()
    model: str
    firmware: str
    health: Health
    notices: list[str]
    running: bool | None
    scope_says: str | None
    channels: dict[str, ChannelOut]
    timebase: TimebaseOut
    trigger: TriggerOut
    acquisition: AcquisitionOut
    outputs: list[str]
    last_capture_id: str | None = None
    # Only the base asks for it, for a type that has setups.
    saved_setup_id: SkipJsonSchema[None] = Field(None, exclude=True)

    def flat(self) -> dict[str, Value | None]:
        """Each setting by its name, such as "CH1 offset", without what isn't one."""
        found = _flat(self) | {"running": self.running}
        del found["trigger position"], found["trigger level_unit"]
        return found

    def unit_of(self, name: str) -> str | None:
        """The unit of a setting in ``flat``, or None if its name says it."""
        first, _, field = name.partition(" ")
        if field == "level":
            return self.trigger.level_unit
        in_unit = field in ("scale_per_div", "offset")
        return self.channels[first].unit if in_unit else None


def _flat(source: SettingsIn | ScreenStatus, **options: bool) -> dict[str, Any]:
    parts = {"timebase": source.timebase, "trigger": source.trigger}
    parts |= {"acquisition": source.acquisition} | source.channels
    return {
        f"{part} {name}": value
        for part, fields in parts.items()
        for name, value in fields.model_dump(**options).items()
    }


class Changed(BaseModel):
    before: Value
    after: Value


class SettingsOut(ToolResult):
    """Each setting asked for, by its name, such as "CH1 offset", and each other one that
    changed with them."""

    settings: dict[str, Setting] = Field(default_factory=dict)
    also_changed: dict[str, Changed] = Field(default_factory=dict)


class ChannelNumbers(BaseModel):
    """In ``unit``. A null has no valid point."""

    unit: str
    inverted: bool | None
    min: float | None
    max: float | None
    mean: float | None
    rms: float | None
    ac_rms: float | None
    pk_pk: float | None
    clipped: int
    points: int
    first_s: float
    step_s: float


class ScreenOut(ToolResult):
    capture_id: str
    read_wall: float
    channels: dict[str, ChannelNumbers]
    left_out: list[str]
    settings: dict
    warnings: list[str]


def amount(value: object, unit: str | None) -> str:
    """A value as a sentence says it, in its unit."""
    if value is None:
        return "not read"
    text = f"{value:.7g}" if isinstance(value, float) else str(value)
    if unit is None:
        return text
    return f"{text} (in an unknown unit)" if unit == "unknown" else f"{text} {unit}"


def in_words(channels: dict[str, ChannelOut]) -> list[str]:
    """What has to be known before a channel's numbers are taken for volts."""
    said = []
    for ch, channel in channels.items():
        if channel.unit is None:
            said.append(
                f"{ch}'s unit couldn't be read, so its numbers may not be volts."
            )
        elif channel.unit == "unknown":
            said.append(
                f"{ch}'s numbers are in an unknown unit, not known to be volts."
            )
        elif channel.unit != "V":
            said.append(f"{ch}'s numbers are in {channel.unit}, not in volts.")
        if channel.inverted:
            said.append(
                f"{ch} is inverted: its numbers have the signal's opposite sign."
            )
        elif channel.inverted is None:
            said.append(f"Whether {ch} is inverted couldn't be read.")
    return said


def _took(name: str, asked: Value, read: Value | None) -> bool:
    """Whether a setting reads as asked. An offset or a level goes out to a millionth."""
    if isinstance(asked, bool | str) or not isinstance(read, int | float):
        return asked == read
    slack = 6e-7 if name.endswith((" offset", " level")) else 0.0
    return abs(asked - read) <= max(1e-5 * abs(asked), slack)


@equipment_class
class UncountedScope(ScopeDriver, metaclass=ABCMeta):
    """The scopes that have no count of their records. See the module docstring."""

    instructions_paragraph = INSTRUCTIONS_PARAGRAPH

    @classmethod
    def check_class(cls) -> None:
        check_kept(
            cls,
            UncountedScope,
            set(own_methods(UncountedScope)) - UncountedScope.__abstractmethods__,
            "the scope class's own policy, which a family doesn't change",
        )
        check_record_hooks(cls)
        check_hooks(cls, UncountedScope, UncountedScope.__abstractmethods__)

    # Hooks, beside those of ScopeDriver. A channel's volts there are its own unit here.

    @abstractmethod
    def status_word(self, ctx: SequenceContext) -> str | None:
        """The scope's own word for what it's doing, from one query. None: not read."""

    @abstractmethod
    def says_stopped(self, word: str) -> bool:
        """Whether that word is the one for a stopped scope. No I/O."""

    @abstractmethod
    def channel_details(self, ctx: SequenceContext, ch: str) -> ChannelDetails:
        """The rest of ``channel_get``."""

    @abstractmethod
    def scope_details(
        self, ctx: SequenceContext, trigger: TriggerSettings
    ) -> ScopeDetails:
        """The rest of the settings, asking only what applies to this ``trigger``."""

    @abstractmethod
    def problem(self, args: SettingsIn, now: ScreenStatus | None) -> str | None:
        """Why the scope can't take the request, with the nearest values that it can.
        None: it can, or that can't be told yet. ``now`` is None before anything is read.
        No I/O."""

    # The class's own methods

    def validate_unit(self, unit: UnitConfig) -> None:
        if unit.limits:
            raise ConfigError(
                f"scope {unit.name}: a scope has no outputs, so it takes no limits;"
                f" remove its limits for {', '.join(sorted(unit.limits))}"
            )

    def running(self, ctx: SequenceContext) -> bool | None:
        word = self.status_word(ctx)
        return None if word is None else not self.says_stopped(word)

    def trigger_state(self, ctx: SequenceContext) -> TriggerState:
        """Always unknown, with nothing sent: no word of such a scope is explained."""
        return "unknown"

    def _status(self, ctx: SequenceContext, *, restoring: bool = False) -> ScreenStatus:
        """Every setting, read now. It also refreshes what bench_status shows."""
        read = self._channels(ctx)
        channels = {ch: self._channel_out(ctx, ch, read[ch]) for ch in read}
        timebase, trigger = self.timebase_get(ctx), self.trigger_get(ctx)
        details = self.scope_details(ctx, trigger)
        acquisition = self.acquisition_get(ctx)
        word = self.status_word(ctx)
        running = None if word is None else not self.says_stopped(word)
        snap = self._compact(read, running, "unknown")
        ctx.unit.snapshot, ctx.unit.snapshot_at = snap, snap["observed_at"]
        identity = ctx.unit.identity
        assert identity is not None
        source = channels.get(trigger.source or "")
        frozen = ctx.frozen_notice
        result = ScreenStatus(
            model=identity.row.idn_model,
            firmware=identity.firmware,
            health=ctx.unit.health,
            notices=[
                *in_words(channels),
                *ctx.unit.notices,
                *([] if frozen is None else [frozen]),
            ],
            running=running,
            scope_says=word,
            channels=channels,
            timebase=TimebaseOut(
                seconds_per_div=timebase.seconds_per_div,
                offset_s=timebase.delay_s,
                record_length=timebase.record_length_nominal,
                sample_rate_hz=details.sample_rate_hz,
                mode=details.time_mode,
                zoom=details.zoom,
            ),
            trigger=TriggerOut(
                type=trigger.type,
                mode=trigger.mode,
                source=trigger.source,
                slope=trigger.slope,
                level=trigger.level_v,
                level_unit=source and source.unit,
                coupling=details.trigger_coupling,
                noise_reject=details.noise_reject,
                holdoff_s=trigger.holdoff_s,
                position=details.trigger_position,
            ),
            acquisition=AcquisitionOut(
                mode=acquisition.mode, averages=acquisition.averages
            ),
            outputs=self.outputs_inventory(),
        )
        result._generation = ctx.unit.generation
        return result

    def _channel_out(
        self, ctx: SequenceContext, ch: str, read: ChannelSettings
    ) -> ChannelOut:
        return ChannelOut(
            enabled=read.enabled,
            scale_per_div=read.volts_per_div,
            offset=read.offset_v,
            coupling=read.coupling,
            probe_ratio=read.probe_ratio,
            bandwidth_limit=read.bandwidth_limit,
            **dataclasses.asdict(self.channel_details(ctx, ch)),
        )

    @tool(name="status", title="Scope status", effect=Effect.PASSIVE)
    async def status(self, call: CallContext, args: StatusArgs) -> ScreenStatus:
        """Check the scope's settings and status without changing them.
        Each channel's scale and offset, and the trigger level, are in the unit named
        beside them, which can be amps or watts. Look at inverted too. A null reading is
        unavailable or doesn't apply. scope_says is the scope's own word for what it's
        doing, and only a stop can be told from it: never take it for a trigger.
        The trigger position is the scope's too: -2 means that it isn't triggered.
        Includes fixed outputs and the last capture ID."""
        return await super().status(call, args)

    # Settings

    @tool(name="configure", title="Configure the scope", effect=Effect.CONFIGURE)
    async def configure(self, call: CallContext, args: SettingsIn) -> SettingsOut:
        """Change the scope's settings, let it run (true) or stop it (false).
        A channel's scale_per_div and offset, and the trigger level, are in the channel's
        own unit: see <instrument>_status. Probe ratio is 10 for a 10X probe, and
        changing it moves the scale, offset and level. Scales go in steps of 1, 2 and 5
        times the probe ratio, unless the fine scale was switched on at the panel. A
        longer record_length needs fewer channels on. A positive offset_s shows what
        comes later after the trigger. A source, slope or level selects the edge trigger.
        A value that the scope can't take is refused with the nearest that it can.
        settings has each value asked for and the one read back, and also_changed every
        other setting that changed with them."""

        def check(row: ScopeModelRow | None) -> None:
            self._refuse(self.problem(args, None))

        out = await self._configure(
            call,
            check,
            lambda ctx: self._change(ctx, args),
            empty=args == SettingsIn(),
        )
        return SettingsOut() if isinstance(out, ConfigureOut) else out

    def _refuse(self, problem: str | None) -> None:
        if problem is not None:
            raise ToolError(problem, unit=self.unit.name)

    def _change(self, ctx: SequenceContext, args: SettingsIn) -> SettingsOut:
        before = self._status(ctx)
        self._refuse(self.problem(args, before))
        time, trigger = args.timebase, args.trigger
        if trigger.mode is not None:
            self.trigger_set(ctx, TriggerChange(mode=trigger.mode))
        if args.run:
            self.run(ctx)
        if args.run or (trigger.mode is not None and before.running is False):
            self._follow(ctx, running=True)  # a new mode can start a stopped scope
        for ch, asked in args.channels.items():
            change = ChannelChange(
                enabled=asked.enabled,
                volts_per_div=asked.scale_per_div,
                offset_v=asked.offset,
                coupling=asked.coupling,
                probe_ratio=asked.probe_ratio,
                bandwidth_limit=asked.bandwidth_limit,
            )
            if change != ChannelChange():
                self.channel_set(ctx, ch, change)
        if time.seconds_per_div is not None or time.record_length is not None:
            self.timebase_set(
                ctx,
                TimebaseChange(
                    seconds_per_div=time.seconds_per_div,
                    record_length_nominal=time.record_length,
                ),
            )
        if time.offset_s is not None or trigger.level is not None:
            # Their ranges hang on what was just sent, as the scope took it.
            last = SettingsIn(
                timebase=TimebaseIn(offset_s=time.offset_s),
                trigger=TriggerIn(source=trigger.source, level=trigger.level),
            )
            self._refuse(self.problem(last, self._status(ctx)))
        if time.offset_s is not None:
            self.timebase_set(ctx, TimebaseChange(delay_s=time.offset_s))
        if args.acquisition.mode is not None:
            self.acquisition_set(ctx, AcquisitionChange(mode=args.acquisition.mode))
        edge = (trigger.source, trigger.slope, trigger.level) != (None,) * 3
        change = TriggerChange(
            type="edge" if edge else None,
            source=trigger.source,
            slope=trigger.slope,
            level_v=trigger.level,
            holdoff_s=trigger.holdoff_s,
        )
        if change != TriggerChange():
            self.trigger_set(ctx, change)
        if args.run is False:
            self.stop(ctx)
            self._follow(ctx, running=False)
        return self._outcome(args.asked(), before, self._status(ctx))

    def _follow(self, ctx: SequenceContext, *, running: bool) -> None:
        """Wait until the status shows it, but no longer than an old one can stand."""
        end = ctx.clock() + FOLLOWS_S
        while self.running(ctx) is not running and ctx.clock() < end:
            self.sleep(0.1)

    def _outcome(
        self, asked: dict[str, Value], before: ScreenStatus, after: ScreenStatus
    ) -> SettingsOut:
        was, now = before.flat(), after.flat()
        wrong = [
            f"{name} reads {amount(now[name], after.unit_of(name))}, and"
            f" {amount(value, after.unit_of(name))} was asked for"
            for name, value in asked.items()
            if not _took(name, value, now[name])
        ]
        changed = {
            name: Changed(before=_value(was[name]), after=_value(value))
            for name, value in now.items()
            if name not in asked and value != was[name]
        }
        if wrong:
            also = [f"{n} from {c.before} to {c.after}" for n, c in changed.items()]
            late = "timebase record_length" in asked and before.running is False
            raise ToolError(
                f"the scope didn't take every setting: {'; '.join(wrong)}."
                + (f" Changed with them: {', '.join(also)}." if also else ""),
                unit=self.unit.name,
                next_step=(
                    "a stopped scope may take a new record length only as it starts:"
                    " call again with run true"
                    if late
                    else f"look at {self.unit.name}_status before the next change"
                ),
            )
        result = SettingsOut(
            settings={
                name: Setting(requested=value, accepted=_value(now[name]))
                for name, value in asked.items()
            },
            also_changed=changed,
            notes=in_words(
                {c: after.channels[c] for c in after.channels if c in _named(asked)}
            ),
        )
        if after.running is False:
            result.notes += [
                f"The scope is stopped, so {name.split()[0]} isn't in the recording that"
                " it holds. Reading it from the screen may get no answer: let the scope"
                " run first."
                for name in now
                if name.endswith(" enabled") and now[name] and not was[name]
            ]
        return result

    # What's on the screen

    @tool(name="screenshot", title="Read the scope's screen", effect=Effect.CONFIGURE)
    async def screenshot(
        self, call: CallContext, args: ScreenshotArgs
    ) -> ScreenshotOut:
        """Return a PNG image of the scope's screen, whether it runs or not. running is
        read just before. The trigger state is always unknown, since the scope doesn't
        explain its own. No setting is changed, and the image isn't saved."""
        return await super().screenshot(call, args)

    @tool(
        name="capture",
        title="Save what's on the scope's screen",
        effect=Effect.CONFIGURE,
        always_load=True,
    )
    async def capture(self, call: CallContext, args: ScreenIn) -> ScreenOut:
        """Save the waveforms that are on the scope's screen now, whether it runs or not.
        Give record="on_screen": this tool takes no new recording, and how old the one on
        the screen is and what triggered it aren't known. It saves the points of the
        screen, not the scope's own samples, for every channel that is on, or for those
        named. Read the notes first: they say if the scope ran or was changed meanwhile.
        Each channel's numbers are in the unit named beside them. For the shape of the
        signal, use capture_window, or capture_info with preview=true."""
        unit = self.unit.name
        if args.channels is not None:
            _distinct(args.channels)
        store = call.app.capture_store
        if store is None:
            raise ToolError("the capture store is unavailable", unit=unit)
        await self._prune(call, store)

        def take(ctx: SequenceContext) -> ScreenOut:
            try:
                return self._screen(ctx, args.channels, store, call.session.public_id)
            except (OSError, StoreRefused) as error:
                raise ToolError(
                    f"capture store failure ({error})", unit=unit
                ) from error

        return await self.sequence_call(
            call, take, label="capture", deadline_s=SCREEN_S, writes=True
        )

    def _wanted(self, now: ScreenStatus, asked: list[Channel] | None) -> list[str]:
        """The channels to read, or a refusal where the screen's points would lack a time
        or a unit, or could get no answer."""
        time = now.timebase
        if time.mode not in ("yt", "roll") or time.zoom is not False:
            what = (
                "its time mode is XY"
                if time.mode == "xy"
                else "its zoom is on"
                if time.zoom
                else "its time mode or its zoom couldn't be read"
            )
            raise ToolError(
                f"can't tell the times of what's on the screen: {what}",
                unit=self.unit.name,
                next_step="turn that off at the scope's panel, then read the screen again",
            )
        on = {ch: channel.enabled for ch, channel in now.channels.items()}
        wanted = asked or [ch for ch in on if on[ch] is not False]
        for ch in wanted:
            channel = now.channels[ch]
            if channel.enabled is False:
                raise ToolError(
                    f"{ch} is off, so it isn't on the screen", unit=self.unit.name
                )
            if channel.enabled is None or channel.unit is None:
                raise ToolError(
                    f"couldn't read {ch}'s unit, or whether it's on",
                    unit=self.unit.name,
                )
        if not wanted:
            raise ToolError("no channel is on", unit=self.unit.name)
        return wanted

    def _screen(
        self,
        ctx: SequenceContext,
        asked: list[Channel] | None,
        store: CaptureStore,
        session: str,
    ) -> ScreenOut:
        before = self._status(ctx)
        wanted = self._wanted(before, asked)
        store.check_space(64 * 1024 * len(wanted))
        taken = self.services.wall()
        waves: dict[str, Waveform] = {}
        left_out = []
        with store.stage() as stage:
            for ch in wanted:
                try:
                    waves[ch] = self._screen_channel(ctx, ch, before, stage)
                except Turned as why:
                    left_out.append(f"{ch} is left out: {why.what}.")
            after = self._status(ctx)
            if not waves:
                raise ToolError(
                    f"nothing on the screen could be read. {' '.join(left_out)}",
                    unit=self.unit.name,
                )
            notes = left_out + self._moments(before, after, len(wanted)) + [AGE]
            notes += in_words({ch: before.channels[ch] for ch in waves})
            if before.timebase.mode == "roll":
                notes.append("The scope is in roll mode, where time 0 isn't a trigger.")
            if before.acquisition.mode == "average":
                notes.append(
                    "How many acquisitions the average has so far isn't known."
                )
            numbers = {ch: _numbers(wf) for ch, wf in waves.items()}
            warnings = [
                f"{ch} has {n.clipped} points at the edge of the range that the screen's"
                " points have, or with nothing recorded"
                for ch, n in numbers.items()
                if n.clipped
            ]
            settings = {
                "timebase": before.timebase.model_dump(exclude={"sample_rate_hz"}),
                "trigger": before.trigger.model_dump(),
                "acquisition": before.acquisition.model_dump(),
            }
            identity = ctx.unit.identity
            assert identity is not None
            ctx.check_cancelled()
            record = stage.publish(
                unit=ctx.unit.name,
                model=identity.row.idn_model,
                firmware=identity.firmware,
                taken_wall=taken,
                session_public_id=session,
                label="reused",
                bracket=None,
                stimulus=None,
                numacq=None,
                averages=before.acquisition.averages,
                settings=settings,
                notes=notes,
                warnings=warnings,
            )
        return ScreenOut(
            capture_id=record.id,
            read_wall=taken,
            channels=numbers,
            left_out=[ch for ch in wanted if ch not in waves],
            settings=settings
            | {"channels": {ch: before.channels[ch].model_dump() for ch in waves}},
            notes=list(notes),
            warnings=warnings,
        )

    def _screen_channel(
        self, ctx: SequenceContext, ch: str, now: ScreenStatus, stage: CaptureStaging
    ) -> Waveform:
        """One channel's points, staged. A second try if its numbers changed meanwhile."""
        try:
            raw = self.waveform_read(ctx, ch, width=1)
        except Turned:
            raw = self.waveform_read(ctx, ch, width=1)
        channel = now.channels[ch].model_dump(exclude={"unit", "inverted"})
        if self.sample_meaning(raw).unit == "V":
            channel["volts_per_div"] = channel.pop("scale_per_div")
            channel["offset_v"] = channel.pop("offset")
        return self.keep_channel(
            stage, raw, self.to_waveform(raw), {"points": "screen"} | channel
        )

    def _moments(
        self, before: ScreenStatus, after: ScreenStatus, channels: int
    ) -> list[str]:
        """Whether the channels show one moment, as far as that can be told."""
        was, now = before.flat(), after.flat()
        said = []
        turned = [
            f"{name} from {amount(was[name], before.unit_of(name))} to"
            f" {amount(value, after.unit_of(name))}"
            for name, value in now.items()
            if value != was[name] and name not in ("running", "timebase sample_rate_hz")
        ]
        if turned:
            said.append(
                f"Somebody changed the scope while it was read: {', '.join(turned)}. The"
                " channels may show different moments, and the settings here are those"
                " from before."
            )
        words = listed(dict.fromkeys(str(s.scope_says) for s in (before, after)))
        if before.running is not False or after.running is not False:
            said.append(
                f"The scope ran while it was read (it said {words}), so the channels may"
                " show different moments."
            )
        elif channels > 1 and not turned:
            said.append(
                "The scope read as stopped before and after, so the channels are from one"
                " recording, unless somebody started the scope just before or while it"
                " was read."
            )
        return said


def _named(asked: dict[str, Value]) -> set[str]:
    return {name.partition(" ")[0] for name in asked}


def _value(value: Value | None) -> Value:
    return "not read" if value is None else value


def _numbers(wf: Waveform) -> ChannelNumbers:
    stats = channel_summary(wf)
    kept = wf.provenance["settings"]
    names = ("min", "max", "mean", "rms", "ac_rms", "pk_pk", "clipped", "points")
    return ChannelNumbers(
        unit=kept.get("unit", "V"),
        inverted=kept.get("inverted"),
        first_s=stats.t0,
        step_s=stats.dt,
        **{name: getattr(stats, name) for name in names},
    )
