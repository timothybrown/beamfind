"""A scope that doesn't count its records (``UncountedScope``), such as Rigol's DS1000Z.

Nothing that such a scope answers shows that a record is new. A read of the screen says
each time that its age and its trigger aren't known. For a new one, the points before a
Single are compared with those after it.

- **Units.** A channel can be in amps or watts, and inverted. ``ChannelSettings`` calls
  everything volts, so the results here have fields of their own, and ``unit`` and
  ``inverted`` stand beside the numbers.
- **Settings.** ``configure`` reads everything, writes, then reads everything again. The
  ranges hang on each other and mostly aren't known, so the read-back decides: what the
  scope put on the next step of its own grid counts as taken, with both values in the
  result (``_took``), and anything further off is an error. The result names every other
  setting that changed.
- **The screen.** ``waveform_read`` gives the points of the screen, with the numbers that
  the scope gives with them. It raises ``Turned`` if those changed meanwhile, since the
  volts or the times would then be wrong.
- **A new recording** (``_reference``, ``_judge``). Noise makes two recordings differ, so
  points that differ from those before are new. It's a guess that holds on an ordinary
  bench, and no more: a Stop pressed halfway gives part of each, and a clean signal can
  give the same points twice. The result says what isn't known, and gives the points.
"""

import dataclasses
import math
from abc import ABCMeta, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Annotated, Any, ClassVar, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
    PrivateAttr,
    StrictBool,
    StrictInt,
)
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
    equipment_type,
    own_methods,
    tool,
)
from beamfind.scope.base import ImpedanceIn
from beamfind.scope.capture import _distinct
from beamfind.scope.captures import CaptureStaging, CaptureStore
from beamfind.scope.configure import ConfigureOut, Number, Setting, check_models
from beamfind.scope.driver import (
    DigitalScope,
    ScopeModelRow,
    ScreenshotArgs,
    ScreenshotOut,
    StatusArgs,
    check_record_hooks,
)
from beamfind.scope.summary import channel_summary, empty_codes
from beamfind.scope.types import (
    AcquisitionChange,
    Channel,
    ChannelChange,
    ChannelSettings,
    RawWaveform,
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
- <instrument>_capture compares a new one with what was on the screen before. Read its \
notes first.
- Beamfind never clears a scope. If one stops answering, do what the refusal says.
"""
# How long to wait for the scope's status to follow a run or a stop. Another make showed
# its old state for 1.4 s.
# untested: dho800-waits
# untested: ds1000z-waits
# untested: sds800-waits
FOLLOWS_S = 2.0
SCREEN_S = 60.0
LOCKS = {
    "locked": "The keys at the scope's panel are locked, and not by Beamfind.",
    "unknown": "Whether the keys at the scope's panel are locked couldn't be read.",
}
# untested: ds1000z-no-answer
NOTHING_TO_SEND = (
    "If it waits for a trigger or its screen was cleared, it may have nothing to send:"
    " let it trigger first."
)
CUT_OFF = (
    "A signal that was cut off before the scale or the offset was changed isn't counted as"
    " clipped."
)
AGE = (
    "This was read from the screen. Its age and its trigger aren't known. A scope stopped"
    " while it was recording can show an older recording behind the new points."
)
NEW = (
    "This is a new recording: its points differ from those of one that Beamfind forced just"
    " before."
)
CANT_TELL = "Beamfind can't tell whether this is new: "
# untested: dho800-new-recording
# untested: ds1000z-new-recording
# untested: sds800-new-recording
UNTRIED = (
    "Nobody has tried this way on a real one yet. Part of this can be older if the scope"
    " triggered very early, or if somebody pressed Stop at the scope. After a Stop it may"
    " not have triggered at all. If something's off, please tell us at"
    " github.com/timothybrown/beamfind/issues."
)
BY_TRIGGER = "Its trigger or the Force key started it: the scope doesn't say which."
IN_AUTO = (
    "The scope's trigger mode reads auto now, in which it records without a trigger, too. So"
    " Beamfind can't tell whether this recording had one."
)
RAN_ON = (
    "The scope ran on after Beamfind forced it, and was then stopped. This can be parts of"
    " two recordings, with a false step between them."
)
CAREFUL = "Careful:"  # begins a doubt that comes before everything else
LEFT_STOPPED = (
    "The scope is stopped, in its single mode. To let it go on, set a trigger mode with"
    " run true."
)
FORCED_TO_SEE = (
    "Beamfind had to force a recording to see that, so what was on the screen is gone."
)
# untested: dho800-screen-only
# untested: ds1000z-screen-only
MEMORY = (
    "reading the scope's whole memory isn't there yet: Beamfind reads the points of the"
    " screen"
)
LONGEST_S = 30.0
# How many times longer than the length that's set a recording can be, on a scope that says
# its lengths. An owner's was a quarter longer. Its rate has steps of up to two and a half,
# and the simulator's comes to twice.
LONGER_BY = 2
READING_S = 60.0

type Value = bool | int | float | str
type _Keep = tuple[CaptureStore, str]  # and the session's public ID


class Turned(ToolError):
    """A channel's points didn't come whole, or the numbers that go with them changed or
    don't fit its settings. It's read once more, and then left out."""


@dataclass(frozen=True)
class ChannelDetails:
    """What ``ChannelSettings`` has no field for. None: not read. ``unit`` is "V", "A",
    "W" or "unknown", which is what the scope itself can say."""

    unit: str | None = None
    inverted: bool | None = None
    fine_scale: bool | None = None
    impedance: str | None = None  # None too on a scope that has 1 megohm alone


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
    # Of each channel, in what the scope holds. A family with ``most_points`` gives it.
    points: int | None = None
    # What else is on that keeps the points from being one plain recording.
    other_mode: str | None = None
    # The record lengths that it takes with the channels that are on, if it says which.
    lengths: tuple[int, ...] = ()


# What a call may ask


class ChannelIn(ImpedanceIn):
    enabled: StrictBool | None = None
    probe_ratio: Number | None = Field(None, gt=0)
    scale_per_div: Number | None = Field(None, gt=0)
    offset: Number | None = None
    coupling: Literal["ac", "dc", "gnd"] | None = None
    bandwidth_limit: (
        Literal["20mhz", "25mhz", "100mhz", "200mhz", "250mhz", "full"] | None
    ) = None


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
        found = {k: v for k, v in found.items() if not k.endswith(" max_v")}
        return found if self.run is None else found | {"running": self.run}


type Named = (
    Annotated[list[Channel], Field(min_length=1), AfterValidator(_distinct)] | None
)
Wait = Annotated[Number, Field(gt=0, le=60)]


class ScreenIn(ToolInput):
    record: Literal["new", "on_screen"] = "new"
    channels: Named = None
    points: Literal["screen", "memory"] = "screen"
    timeout_s: Wait | None = None
    if_no_trigger: Literal["fail", "force"] | None = None


class ArmIn(ToolInput):
    channels: Named = None


class FetchIn(ToolInput):
    timeout_s: Wait = 10.0
    if_no_trigger: Literal["fail", "force"] = "fail"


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
    impedance: str | None = Field(None, exclude_if=lambda ohms: ohms is None)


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
    _held: int | None = PrivateAttr(None)
    _other_mode: str | None = PrivateAttr(None)
    _lengths: tuple[int, ...] = PrivateAttr(())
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
        found |= {f"{ch} impedance": c.impedance for ch, c in self.channels.items()}
        del found["trigger position"], found["trigger level_unit"]
        return found

    def unit_of(self, name: str) -> str | None:
        """The unit of a setting in ``flat``, or None if it has none."""
        first, _, field = name.partition(" ")
        if field == "level":
            return self.trigger.level_unit
        if field in ("seconds_per_div", "offset_s", "holdoff_s"):
            return "s"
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


class Taken(Setting):
    """``unit`` is there if the value has one."""

    unit: str | None = Field(None, exclude_if=lambda unit: unit is None)


class Changed(BaseModel):
    """``before_unit`` is there if the value from before has another one than ``unit``."""

    before: Value
    after: Value
    unit: str | None = Field(None, exclude_if=lambda unit: unit is None)
    before_unit: str | None = Field(None, exclude_if=lambda unit: unit is None)


class SettingsOut(ToolResult):
    """Each setting asked for, by its name, such as "CH1 offset", and each other one that
    changed with them."""

    settings: dict[str, Taken] = Field(default_factory=dict)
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
    """``recording`` is "new" only if the points show it."""

    capture_id: str
    recording: Literal["new", "not known"]
    trigger: Literal["trigger or Force key", "forced by Beamfind", "not known"]
    read_wall: float
    channels: dict[str, ChannelNumbers]
    left_out: list[str]
    settings: dict
    warnings: list[str]


class ArmOut(ToolResult):
    waiting: Literal[True] = True
    channels: list[str]


@dataclass(frozen=True)
class _Reference:
    """What was on the screen before a Single: each channel's points, whether a second
    read gave the same, and the settings."""

    channels: list[str]
    points: dict[str, bytes]
    steady: bool
    status: ScreenStatus
    before_s: float  # how long the part before the trigger takes
    after_s: float
    owner: tuple[str, int]  # the session and the connection


def amount(value: object, unit: str | None) -> str:
    """A value as a sentence says it, in its unit."""
    if value is None:
        return "not read"
    text = f"{value:.7g}" if isinstance(value, float) else str(value)
    if unit is None:
        return text
    return f"{text} (in an unknown unit)" if unit == "unknown" else f"{text} {unit}"


def in_words(channels: Mapping[str, ChannelOut | ChannelNumbers]) -> list[str]:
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


def _steps(value: float, ratio: float) -> tuple[float, float]:
    """The steps of 1, 2 and 5, times ``ratio``, on either side of a scale. Both are the
    scale itself if it's one of them."""
    power = math.floor(math.log10(value / ratio))
    steps = [s * 10.0**p * ratio for p in (power, power + 1) for s in (1, 2, 5)]
    low = max(step for step in steps if step <= value * (1 + 1e-6))
    return low, min(step for step in steps if step >= value * (1 - 1e-6))


def digits_hide(value: float, digits: int) -> float:
    """How far off a number can be that was rounded to so many digits."""
    return (
        0.5 * 10.0 ** (math.floor(math.log10(abs(value))) - digits + 1) if value else 0
    )


def _took(
    name: str, asked: Value, now: ScreenStatus, codes_per_div: int, digits: int | None
) -> bool:
    """Whether a setting reads as asked, or as near as the scope's own grid: a code of
    the screen for an offset, a level and a time offset, and the next step for a scale.
    With the fine scale on, a scale can read as anything between two steps. A scope that
    answers with few ``digits`` can't say it any nearer."""
    read = now.flat()[name]
    if isinstance(asked, bool | str) or not isinstance(read, int | float):
        return asked == read
    channel, _, field = name.partition(" ")
    if field in ("scale_per_div", "seconds_per_div"):
        source = now.channels.get(channel)
        low, high = _steps(asked, (source and source.probe_ratio) or 1.0)
        return low * 0.99 <= read <= high * 1.01
    slack = 1e-5 * abs(asked)
    if field == "holdoff_s":
        slack = max(asked / 100, 16e-9)
    elif field in ("offset", "level", "offset_s"):
        scale = now.timebase.seconds_per_div
        if field != "offset_s":
            source = now.channels.get(
                now.trigger.source if field == "level" else channel
            )
            scale = source and source.scale_per_div
        slack = 1.001 * (scale or 0.0) / codes_per_div
        if digits:
            slack += 1.001 * digits_hide(min(abs(asked), abs(read)), digits)
    return abs(asked - read) <= slack


@equipment_class
class UncountedScope(DigitalScope, metaclass=ABCMeta):
    """The scopes that have no count of their records. See the module docstring."""

    instrument_label = "scope"
    instructions_paragraph = INSTRUCTIONS_PARAGRAPH
    # The only ones that it takes, or with ``any_ratio`` the lowest and the highest. A wrong
    # one that it rounds has moved other settings by the time that it's read back, so it's
    # refused first.
    probe_ratios: ClassVar[tuple[float, ...]]
    any_ratio: ClassVar[bool] = False
    codes_per_div: ClassVar[int]  # of the screen's points
    # What the points are, how many bytes each has, and how many a call reads at most, of
    # all channels together. None: the screen always has the same few.
    points_are: ClassVar[str] = (
        "Each channel is the points of the screen, not the scope's own samples."
    )
    own_samples: ClassVar[bool] = False
    # What a result says instead of ``points_are`` if ``own_points`` is False for one of its
    # channels, on a scope that sends its own samples only sometimes.
    others_are: ClassVar[str | None] = None
    # What a result says of a new recording, and of how far that has been tried.
    new_says: ClassVar[str] = NEW
    untried_says: ClassVar[str] = UNTRIED
    bytes_a_point: ClassVar[int] = 1
    most_points: ClassVar[int | None] = None
    # Whether it goes into roll by itself at a long time per division, and out at a shorter.
    rolls_by_itself: ClassVar[bool] = False
    # Whether a stopped one keeps to what the recording that it holds allows. Then it has to
    # run before it takes a much shorter time per division.
    # untested: dho800-stopped-time
    stopped_keeps_its_time: ClassVar[bool] = False
    # Whether it answers with the number that it took while its record length is automatic.
    # untested: dho800-read-back
    auto_reads_as_a_number: ClassVar[bool] = False
    # Whether a model's row has every record length that it takes. Then another is refused
    # before anything is set.
    lengths_listed: ClassVar[bool] = False
    # Whether it chooses its record length itself, and takes none.
    chooses_its_length: ClassVar[bool] = False
    # How many digits its answers have, if that's too few to read a setting back exactly.
    digits_read: ClassVar[int | None] = None
    # Whether it can say that the keys at its panel are locked.
    says_if_locked: ClassVar[bool] = True
    # Whether Beamfind switches an input to 50 ohms, on one that has them.
    sets_50_ohms: ClassVar[bool] = True
    # Whether its zoom changes the points that are read.
    zoom_matters: ClassVar[bool] = True
    # Whether a running one already says how many points its next recording will have.
    says_its_next_points: ClassVar[bool] = False
    # Whether a stopped one ignores a new record length and acquisition mode, and doesn't say
    # which trigger mode it had.
    stop_ends_settings: ClassVar[bool] = False
    # Whether a stopped one only ignores those two, so that it's started before they go out.
    runs_for_settings: ClassVar[bool] = False
    left_stopped: ClassVar[str] = LEFT_STOPPED
    takes_no_limits: ClassVar[str] = "a scope has no outputs"  # why, in a refusal
    _armed: _Reference | None = None
    _doubts: tuple[str, ...] = ()  # of this call's recording, which are kept with it

    @classmethod
    def check_class(cls) -> None:
        check_kept(
            cls,
            equipment_type(cls),
            {*own_methods(UncountedScope)}
            - UncountedScope.__abstractmethods__
            - {"own_points"},
            "the scope class's own policy, which a family doesn't change",
        )
        check_record_hooks(cls)
        hooks = {*UncountedScope.__abstractmethods__, "own_points"}
        check_hooks(cls, UncountedScope, hooks)

    # Hooks, beside those of DigitalScope. A channel's volts there are its own unit here.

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
    def single(self, ctx: SequenceContext) -> None:
        """Wait for one trigger, then stop."""

    @abstractmethod
    def force(self, ctx: SequenceContext) -> None:
        """Trigger a scope that waits."""

    def own_points(self, raw: RawWaveform) -> bool:
        """Whether these points are the scope's own samples. No I/O."""
        return self.own_samples

    # The class's own methods

    def validate_unit(self, unit: UnitConfig) -> None:
        if unit.limits:
            raise ConfigError(
                f"scope {unit.name}: {self.takes_no_limits}, so it takes no limits;"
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
        self._keep_view(ctx, snap)
        identity = ctx.unit.identity
        assert identity is not None
        source = channels.get(trigger.source or "")
        lock = self.panel_lock_state(ctx)
        frozen = ctx.frozen_notice
        result = ScreenStatus(
            model=identity.row.idn_model,
            firmware=identity.firmware,
            health=ctx.unit.health,
            notices=[
                *([LOCKS[lock]] if lock != "unlocked" and self.says_if_locked else []),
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
        result._held, result._other_mode = details.points, details.other_mode
        result._lengths = details.lengths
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
        changing it may move the scale, offset and level. Scales go in steps of 1, 2 and
        5 times the probe ratio, unless the fine scale was switched on at the panel. A
        longer record_length needs fewer channels on. A positive offset_s shows what
        comes later after the trigger. A source, slope or level selects the edge trigger.
        settings has each value asked for and the one that the scope took, which can be
        the next one on its own grid. also_changed has every other setting that changed
        with them. After an error, look at what it says was changed."""

        def check(row: ScopeModelRow | None) -> None:
            source = {args.trigger.source} - {None, "line"}
            check_models(self, row, channels=(*args.channels, *source))
            length = args.timebase.record_length
            if length is not None and self.chooses_its_length:
                raise ToolError(
                    "this scope chooses its record length itself, by the time per division"
                    " and the channels that are on",
                    unit=self.unit.name,
                    next_step="leave out record_length",
                )
            lengths = row.record_lengths if row and self.lengths_listed else (length,)
            if length is not None and length not in lengths:
                raise ToolError(
                    f"the scope has no record_length {length}. It has"
                    f" {', '.join(map(str, lengths))}, the longest with fewer channels on",
                    unit=self.unit.name,
                )
            for ch, asked in args.channels.items():
                if asked.impedance and not self.sets_50_ohms:
                    raise ToolError(
                        f"Beamfind doesn't switch {ch} between 1 megohm and 50 ohms on this"
                        " scope",
                        unit=self.unit.name,
                        next_step="do it at the scope's panel",
                    )
                limit, limits = asked.bandwidth_limit, self.capabilities.bw_limits
                if limit not in (None, *limits):
                    raise ToolError(
                        f"{ch}'s bandwidth limit can be {listed(limits)}, not {limit}",
                        unit=self.unit.name,
                    )
                ratio, ratios = asked.probe_ratio, self.probe_ratios
                taken = ratio in ratios
                if ratio is not None and self.any_ratio:
                    taken = ratios[0] <= ratio <= ratios[-1]
                if ratio is not None and not taken:
                    near = [r for r in ratios if r < ratio][-1:]
                    near += [r for r in ratios if r > ratio][:1]
                    raise ToolError(
                        f"{ch}'s probe ratio can't be {ratio!r}. The nearest it can be:"
                        f" {listed(f'{r:g}' for r in near)}",
                        unit=self.unit.name,
                    )

        out = await self._configure(
            call,
            check,
            lambda ctx: self._change(ctx, args),
            empty=args == SettingsIn(),
        )
        return SettingsOut() if isinstance(out, ConfigureOut) else out

    def _change(self, ctx: SequenceContext, args: SettingsIn) -> SettingsOut:
        before = self._status(ctx)
        time, trigger = args.timebase, args.trigger
        if args.run and (trigger.mode or before.trigger.mode) == "single":
            raise ToolError(
                "in the single mode the scope takes one recording and stops. To let it"
                " run, set the trigger mode to auto or normal too",
                unit=self.unit.name,
            )
        if self.stop_ends_settings or self.runs_for_settings:
            self._check_runs(args, before)
        timed = (time.seconds_per_div, time.offset_s) != (None, None)
        leaves_roll = self.rolls_by_itself and before.timebase.mode == "roll"
        if timed and before.timebase.mode != "yt" and not leaves_roll:
            raise ToolError(
                "seconds_per_div and offset_s are only set in the YT time mode, and the"
                f" scope's reads {before.timebase.mode or 'as none that is known'}",
                unit=self.unit.name,
                next_step="choose YT at the scope's panel, or leave these two out",
            )
        for ch, asked in args.channels.items():
            if asked.impedance and before.channels[ch].impedance is None:
                raise ToolError(
                    f"{ch}'s input has 1 megohm alone on this scope, or its impedance couldn't"
                    " be read. Nothing was changed",
                    unit=self.unit.name,
                )
        self._armed = None
        if trigger.mode is not None:  # first, since it can start a stopped scope
            self.trigger_set(ctx, TriggerChange(mode=trigger.mode))
        if args.run is False:  # then the rest is set on a stopped scope
            self.stop(ctx)
            self._follow(ctx, running=False)
        starts = args.run or (args.run is None and trigger.mode is not None)
        starts &= before.running is False
        early = timed and self.stopped_keeps_its_time
        early |= self.runs_for_settings and self._runs_only(args)
        if starts and early:
            self.run(ctx)
            self._follow(ctx, running=True)
        elif starts and self.stop_ends_settings:  # its mode has started it
            self._follow(ctx, running=True)
        for ch, asked in args.channels.items():
            change = ChannelChange(
                enabled=asked.enabled,
                volts_per_div=asked.scale_per_div,
                offset_v=asked.offset,
                coupling=asked.coupling,
                probe_ratio=asked.probe_ratio,
                bandwidth_limit=asked.bandwidth_limit,
                impedance=asked.impedance,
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
        if args.run:
            self.run(ctx)
        if args.run or starts:
            self._follow(ctx, running=True)
        return self._outcome(args.asked(), before, self._status(ctx))

    @staticmethod
    def _runs_only(args: SettingsIn) -> bool:
        """Whether something is asked that such a scope takes only while it runs."""
        return (args.timebase.record_length, args.acquisition.mode) != (None, None)

    def _check_runs(self, args: SettingsIn, before: ScreenStatus) -> None:
        """Refuse what a stopped scope of this kind would ignore. Nothing is sent."""
        mode, stops = args.trigger.mode, args.run is False
        stays = stops or (before.running is False and mode is None)
        stays &= not (self.runs_for_settings and args.run)
        why = None
        if self._runs_only(args) and stays:
            why = "takes a new record_length or acquisition mode only while it runs"
        elif self.runs_for_settings:
            return
        elif args.run and before.running is False and mode is None:
            why = "doesn't say which trigger mode it had"
        elif stops and mode is not None:
            why = "has no trigger mode, and a new one would start it"
        if why is not None:
            raise ToolError(
                f"this scope, once stopped, {why}. Nothing was changed",
                unit=self.unit.name,
                next_step=(
                    "stop it in a call of its own, after the rest"
                    if stops
                    else 'call again with run true and trigger {"mode": "auto"} or'
                    ' {"mode": "normal"} too. That replaces what the scope holds'
                ),
            )

    def _follow(self, ctx: SequenceContext, *, running: bool) -> None:
        """Wait until the status shows it, but no longer than an old one can stand."""
        end = ctx.clock() + FOLLOWS_S
        while self.poll_running(ctx) is not running and ctx.clock() < end:
            self.sleep(0.1)

    def _outcome(
        self, asked: dict[str, Value], before: ScreenStatus, after: ScreenStatus
    ) -> SettingsOut:
        was, now = before.flat(), after.flat()

        def differs(name: str) -> str:
            wanted = f"{name}: {amount(asked[name], after.unit_of(name))} was asked for"
            if now[name] is None:
                return f"{wanted}, and it can't be read"
            return (
                f"{wanted}, and the scope took {amount(now[name], after.unit_of(name))}"
            )

        wrong = [
            n
            for n, value in asked.items()
            if not _took(n, value, after, self.codes_per_div, self.digits_read)
            and not (
                self.auto_reads_as_a_number
                and value == "auto"
                and isinstance(now[n], int)
            )
        ]
        changed = {
            name: Changed(
                before=_value(was[name]),
                after=_value(value),
                unit=(unit := after.unit_of(name)),
                before_unit=None if unit == (had := before.unit_of(name)) else had,
            )
            for name, value in now.items()
            if value != was[name]
        }
        if wrong:
            also = [
                f"{n} from {amount(was[n], before.unit_of(n))} to {amount(now[n], c.unit)}"
                for n, c in changed.items()
            ]
            # untested: ds1000z-stopped-length
            waits = {"timebase record_length", "timebase seconds_per_div"} & {*wrong}
            late = waits and before.running is False
            raise ToolError(
                f"the scope didn't take every setting. {'; '.join(map(differs, wrong))}."
                + (f" This call changed {', '.join(also)}." if also else ""),
                unit=self.unit.name,
                next_step=(
                    "a stopped scope may take a new time per division or record length"
                    " only once it runs: call again with run true and a trigger mode"
                    if late
                    else "ask for a value that this scope has, or put back what changed"
                ),
            )
        named = {name.partition(" ")[0] for name in asked}
        if "trigger level" in {*asked, *changed}:
            named.add(after.trigger.source or "")
        result = SettingsOut(
            settings={
                name: Taken(
                    requested=value,
                    accepted=_value(now[name]),
                    unit=after.unit_of(name),
                )
                for name, value in asked.items()
            },
            also_changed={n: c for n, c in changed.items() if n not in asked},
            notes=in_words(
                {c: after.channels[c] for c in after.channels if c in named}
            ),
        )
        result.notes += [
            f"{differs(name)}."
            for name, value in asked.items()
            if isinstance(value, float)
            and not math.isclose(value, now[name], rel_tol=1e-5)
        ]
        # untested: ds1000z-no-answer
        if after.running is False:
            result.notes += [
                f"The scope is stopped, so {name.split()[0]} may not be in the recording that"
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
        title="Record with the scope",
        effect=Effect.CONFIGURE,
        always_load=True,
    )
    async def capture(self, call: CallContext, args: ScreenIn) -> ScreenOut:
        """Take one new recording and save it, or with record="on_screen" save what's on
        the scope's screen now.
        A new one waits for one trigger with the settings that the scope has, up to
        timeout_s (10 s), and leaves the scope stopped. With if_no_trigger="force"
        Beamfind then triggers it. The scope can't say whether a recording is new, so
        Beamfind first forces one, which replaces what's on the screen, and compares.
        recording is "new" if they differ, else "not known": read the notes first. For an
        event that you cause, use <instrument>_arm before it.
        It saves the points of the screen for every channel that is on, or for those named.
        The notes say if those are the scope's own samples. Each channel's numbers are in the unit named
        beside them. For the shape of the signal, use capture_window, or capture_info
        with preview=true."""
        unit = self.unit.name
        if args.points == "memory":
            raise ToolError(MEMORY, unit=unit, next_step='leave out points="memory"')
        new = args.record == "new"
        if not new and (args.timeout_s or args.if_no_trigger):
            raise ToolError(
                'timeout_s and if_no_trigger are for a new recording: with "on_screen"'
                " nothing is waited for",
                unit=unit,
            )
        timeout_s = args.timeout_s or 10.0

        def take(ctx: SequenceContext, keep: _Keep) -> ScreenOut:
            self._doubts = ()
            if not new:
                return self._screen(ctx, args.channels, *keep)
            reference = self._reference(ctx, args.channels, call.session.token)
            self._doubts = ()
            self.single(ctx)
            forced = self._triggers(
                ctx, reference, timeout_s, args.if_no_trigger, stop=True
            )
            return self._screen(ctx, reference.channels, *keep, (reference, forced))

        most = (
            self.slow_link_s
            + SCREEN_S
            + (timeout_s + READING_S + 5 * LONGEST_S if new else 0)
        )
        return await self._keeping(call, take, "capture", most, args.channels)

    @tool(name="arm", title="Arm the scope", effect=Effect.CONFIGURE)
    async def arm(self, call: CallContext, args: ArmIn) -> ArmOut:
        """Make the scope wait for one trigger, for an event that you cause next, such as
        a supply's turn-on. Set the channels, the time and the trigger first. Then cause
        the event, and call <instrument>_fetch. A setting that's changed in between ends
        the arm."""

        def wait(ctx: SequenceContext) -> ArmOut:
            reference = self._reference(ctx, args.channels, call.session.token)
            self.single(ctx)
            if not self._waits(ctx, reference):
                raise ToolError(
                    "the scope doesn't wait: it triggered at once, or didn't start",
                    unit=self.unit.name,
                    next_step="check the trigger's source and level, so that only the event"
                    ' crosses it. What it recorded is on the screen: record="on_screen"',
                )
            self._armed = reference
            return ArmOut(channels=reference.channels)

        most = self.slow_link_s + READING_S + 4 * LONGEST_S
        return await self.sequence_call(
            call,
            wait,
            label="arm",
            deadline_s=most,
            writes=True,
            before_framing=self._channels_check(args.channels or []),
        )

    @tool(name="fetch", title="Fetch an armed recording", effect=Effect.CONFIGURE)
    async def fetch(self, call: CallContext, args: FetchIn) -> ScreenOut:
        """Save the recording that <instrument>_arm waited for, once it has triggered, or
        wait up to timeout_s for it. If nothing triggers, the scope goes on waiting, so
        you can cause the event again and fetch again. The result is
        <instrument>_capture's: read the notes first."""

        def take(ctx: SequenceContext, keep: _Keep) -> ScreenOut:
            armed, self._doubts = self._armed, ()
            if armed is None:
                why = "nothing is armed, or a setting or a new recording ended it"
            elif armed.owner != (call.session.token, ctx.unit.generation):
                why = "another session armed it, or the scope reconnected since"
            else:
                forced = self._triggers(
                    ctx, armed, args.timeout_s, args.if_no_trigger, stop=False
                )
                out = self._screen(ctx, armed.channels, *keep, (armed, forced))
                # Only now, so that a fetch that failed can be tried again.
                self._armed = None
                if out.recording == "new" and not forced:
                    out.notes.append(
                        "The trigger came after the arm. What caused it isn't known."
                    )
                return out
            unit = self.unit.name
            raise ToolError(
                why,
                unit=unit,
                next_step="a recording may still be on the scope: to see it, use"
                f' {unit}_capture with record="on_screen". Use {unit}_arm only after that,'
                " since it replaces what the scope holds",
            )

        most = self.slow_link_s + SCREEN_S + args.timeout_s + 4 * LONGEST_S
        return await self._keeping(call, take, "fetch", most)

    async def _keeping(
        self,
        call: CallContext,
        take: Callable[[SequenceContext, _Keep], ScreenOut],
        label: str,
        deadline_s: float,
        channels: list[Channel] | None = None,
    ) -> ScreenOut:
        unit = self.unit.name
        store = call.app.capture_store
        if store is None:
            raise ToolError("the capture store is unavailable", unit=unit)
        await self._prune(call, store)

        def kept(ctx: SequenceContext) -> ScreenOut:
            try:
                return take(ctx, (store, call.session.public_id))
            except (OSError, StoreRefused) as error:
                raise ToolError(
                    f"capture store failure ({error})", unit=unit
                ) from error

        return await self.sequence_call(
            call,
            kept,
            label=label,
            deadline_s=deadline_s,
            writes=True,
            before_framing=self._channels_check(channels or []),
        )

    # A new recording

    def _waits(self, ctx: SequenceContext, reference: _Reference) -> bool:
        """Whether the scope waits for its trigger, after a Single."""
        end = ctx.clock() + FOLLOWS_S + 1
        while not (waits := self.poll_running(ctx)) and ctx.clock() < end:
            self.sleep(0.1)
        if waits:  # one that triggers as soon as it can is over by then
            self.sleep(reference.before_s + reference.after_s + FOLLOWS_S)
            waits = self.poll_running(ctx)
        return waits

    def _asked_for(
        self, ctx: SequenceContext, asked: list[Channel] | None, session: str
    ) -> _Reference:
        """What a new recording is to be, with no points yet, or a refusal."""
        now = self._status(ctx)
        wanted = self._wanted(now, asked)
        time = now.timebase
        half = (
            (time.seconds_per_div or math.inf) * self.capabilities.record_divisions / 2
        )
        before_s = max(0.0, half - (time.offset_s or 0.0))
        after_s = max(0.0, half + (time.offset_s or 0.0))
        # untested: dho800-average
        # untested: ds1000z-average
        average = now.acquisition.mode == "average"
        if time.mode == "roll" or average or before_s + after_s > LONGEST_S:
            raise ToolError(
                "can't take a new recording: "
                + (
                    "the scope is in roll mode"
                    if time.mode == "roll"
                    else "the scope is in average mode"
                    if average
                    else f"it would take {before_s + after_s:g} s, and Beamfind waits"
                    f" for {LONGEST_S:g} s at most"
                ),
                unit=self.unit.name,
                next_step=(
                    "switch roll off at the scope's panel or set a shorter"
                    " seconds_per_div, or stop the scope and read the screen"
                    if time.mode == "roll" and self.rolls_by_itself
                    else "change that, or let the scope run and read the screen"
                ),
            )
        if self.says_its_next_points and now.running:  # then nothing is lost
            self._check_size(now._held, wanted, now)
        owner = session, ctx.unit.generation
        return _Reference(wanted, {}, False, now, before_s, after_s, owner)

    def _reference(
        self, ctx: SequenceContext, asked: list[Channel] | None, session: str
    ) -> _Reference:
        """Force one recording with the settings of now, and read it twice. What's on the
        screen without that may lack a channel, or there may be nothing at all, and asking
        for it would cost the connection."""
        new = self._asked_for(ctx, asked, session)
        wanted, now = new.channels, new.status
        self._armed = None
        self.single(ctx)
        self.sleep(new.before_s + 0.5)
        self.force(ctx)
        self.sleep(new.after_s + 0.5)
        self._halt(ctx)
        if self.most_points is not None:
            # Only now does the scope say it: the depth is a limit, and its rate hangs on
            # the channels that are on. With none, or none read, the read itself says so.
            held = self.timebase_get(ctx).record_length_actual or 0
            more = f". {FORCED_TO_SEE} {self.left_stopped}"
            self._check_size(held, wanted, now, more, stopped=True)
        points = self._points(ctx, wanted)
        # untested: dho800-read-twice
        # untested: ds1000z-read-twice
        # untested: sds800-read-twice
        steady = points == self._points(ctx, wanted)
        return dataclasses.replace(new, points=points, steady=steady)

    def _halt(self, ctx: SequenceContext) -> None:
        self.stop(ctx)
        self._follow(ctx, running=False)
        if self.poll_running(ctx):
            raise ToolError(
                "the scope didn't stop when it was told to, so it can't take a recording"
                " for Beamfind",
                unit=self.unit.name,
                next_step="see at the scope what it's doing, such as recording waveforms",
            )

    def _points(self, ctx: SequenceContext, channels: list[str]) -> dict[str, bytes]:
        points = {}
        for ch in channels:
            try:
                points[ch] = self.waveform_read(ctx, ch, width=self.bytes_a_point).codes
            except Turned:
                continue
        return points

    def _triggers(
        self,
        ctx: SequenceContext,
        reference: _Reference,
        timeout_s: float,
        if_no_trigger: str | None,
        *,
        stop: bool,
    ) -> bool:
        """Wait until the scope has stopped and stays so, since a scope can show its old
        state for a while, or stop in the middle. Whether Beamfind forced it. ToolError if
        nothing triggered: then the scope is stopped, or goes on waiting. An arm ends with
        the force. With ``stop`` the Single has just gone out, so ``timeout_s`` begins once
        the part before the trigger is full."""
        holds = max(FOLLOWS_S, reference.before_s + reference.after_s)
        # One that triggered in time still has to fill, and its status can be late.
        fills = reference.after_s + FOLLOWS_S
        first = reference.before_s if stop else 0.0
        if self._stopped_for(ctx, holds, first + timeout_s + fills):
            return False
        if if_no_trigger == "force":
            self._armed = None
            self.force(ctx)
            self.sleep(fills)
            if self.poll_running(ctx):  # some may run on after it
                self.doubt(RAN_ON)
            self._halt(ctx)
            return True
        if stop:
            self._halt(ctx)
        raise ToolError(
            f"nothing triggered in {timeout_s:g} s. The scope"
            + (" is stopped" if stop else " still waits"),
            unit=self.unit.name,
            next_step="check the trigger's source and level, or ask for"
            ' if_no_trigger="force"',
        )

    def doubt(self, text: str) -> None:
        """Say with the result, and keep with the recording, why its numbers may be wrong."""
        self._doubts = tuple(dict.fromkeys((*self._doubts, text)))

    def _stopped_for(self, ctx: SequenceContext, holds: float, wait: float) -> bool:
        end, since = ctx.clock() + wait, None
        while True:
            running, now = self.poll_running(ctx), ctx.clock()
            if running:
                since = None
                if now >= end:
                    return False
            elif since is None:
                since = now
            elif now - since >= holds:
                return True
            self.sleep(0.1)

    def _judge(
        self,
        reference: _Reference,
        points: dict[str, bytes],
        at_first: ScreenStatus,
        after: ScreenStatus,
    ) -> str | None:
        """Why Beamfind can't tell that these points are new, or None if they are.
        ``at_first`` is from just before they were read."""
        both = reference.points.keys() & points.keys()
        if why := self._disturbed(reference, at_first, after):
            return why
        if not reference.steady:
            return "this scope gives different points for one recording."
        if not both:
            return "there was nothing on the screen to compare it with."
        if all(reference.points[ch] == points[ch] for ch in both):
            return "its points are the same as before."
        return None

    def _disturbed(
        self, reference: _Reference, at_first: ScreenStatus, after: ScreenStatus
    ) -> str | None:
        """Whether somebody changed the scope since, or it ran while it was read."""
        before = reference.status
        was, now = before.flat(), after.flat()
        # A Single changes these two itself.
        ours = ("running", "trigger mode", "timebase sample_rate_hz")
        turned = [
            f"{name} from {amount(was[name], before.unit_of(name))} to"
            f" {amount(value, after.unit_of(name))}"
            for name, value in now.items()
            if value != was[name] and name not in ours
        ]
        if turned:
            return f"the scope was changed meanwhile ({', '.join(turned)})."
        if at_first.running is not False or after.running is not False:
            return "the scope ran again before it was read."
        return None

    def _points_read(
        self, ctx: SequenceContext, reference: _Reference, waves: dict[str, Waveform]
    ) -> None:
        """Right after a new recording's points: what a type still asks for ``_judge``."""

    def _wanted(self, now: ScreenStatus, asked: list[Channel] | None) -> list[str]:
        """The channels to read, or a refusal where the screen's points would lack a time
        or a unit, or could get no answer."""
        time = now.timebase
        zoomed = self.zoom_matters and time.zoom is not False
        if time.mode not in ("yt", "roll") or zoomed:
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
        if now._other_mode is not None:
            raise ToolError(
                f"what the scope holds isn't one plain recording: {now._other_mode}",
                unit=self.unit.name,
                next_step="turn that off at the scope's panel, then try again",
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

    def _check_size(
        self,
        points: int | None,
        wanted: list[str],
        now: ScreenStatus,
        more: str = "",
        *,
        stopped: bool = False,
    ) -> None:
        """Refuse to read more than ``most_points``, where each channel has ``points``. If
        the scope says which lengths it takes, the refusal has the call that helps."""
        if self.most_points is None:
            return
        if points is None:
            raise ToolError(
                "couldn't read how many points there are", unit=self.unit.name
            )
        if points * len(wanted) > self.most_points:
            raise ToolError(
                f"each channel has {points:,} points, and Beamfind reads"
                f" {self.most_points:,} at most, of all channels together{more}",
                unit=self.unit.name,
                next_step=self._shorter(len(wanted), now, stopped)
                or "set a shorter record_length, or name fewer channels",
            )

    def _shorter(self, channels: int, now: ScreenStatus, stopped: bool) -> str | None:
        """The call that sets the longest length that Beamfind reads, and before it the one
        that lets a stopped scope run."""
        most = (self.most_points or 0) / channels / LONGER_BY
        if not (fits := [n for n in now._lengths if n <= most]):
            return None
        tool, starts = f"{self.unit.name}_configure", ""
        if stopped or now.running is False:
            mode = "normal" if now.trigger.mode == "normal" else "auto"
            starts = (
                f'first {tool} with {{"run": true, "trigger": {{"mode": "{mode}"}}}}, since a'
                " stopped scope ignores a new length, and then "
            )
        return (
            f'{starts}{tool} with {{"timebase": {{"record_length": {max(fits)}}}}}. Then take'
            f" a new recording"
        )

    def _screen(
        self,
        ctx: SequenceContext,
        asked: list[str] | None,
        store: CaptureStore,
        session: str,
        single: tuple[_Reference, bool] | None = None,
    ) -> ScreenOut:
        """``single`` is what a new recording is compared with, and whether it was
        forced."""
        before = self._status(ctx)
        wanted = self._wanted(before, asked)
        self._check_size(before._held, wanted, before)
        most = self.bytes_a_point * (before._held or 0)
        store.check_space((64 * 1024 + most) * len(wanted))
        taken = self.services.wall()
        waves: dict[str, Waveform] = {}
        points: dict[str, bytes] = {}
        left_out = []
        with store.stage() as stage:
            for ch in wanted:
                try:
                    waves[ch], points[ch] = self._screen_channel(ctx, ch, before, stage)
                except Turned as why:
                    left_out.append(f"{ch} is left out: {why.what}.")
            if single is not None:
                self._points_read(ctx, single[0], waves)
            after = self._status(ctx)
            if not waves:
                raise ToolError(
                    f"nothing on the screen could be read. {' '.join(left_out)}",
                    unit=self.unit.name,
                    next_step=NOTHING_TO_SEND,
                )
            why = (
                None
                if single is None
                else self._judge(single[0], points, before, after)
            )
            new = single is not None and why is None
            by: Literal["triggered", "forced", "new", "reused"]
            by = "new" if new else "reused"
            # No Single ends in auto, so somebody ran the scope since, or it took no other.
            auto = "auto" in (before.trigger.mode, after.trigger.mode)
            if single is not None and new and (single[1] or not auto):
                by = "forced" if single[1] else "triggered"
            still = new and before.running is False and after.running is False
            moments = self._moments(before, after, 1 if still else len(wanted))
            own = [
                wf.provenance["settings"]["points"] == "own" for wf in waves.values()
            ]
            others = None if all(own) else self.others_are
            points_are = f"{CUT_OFF} {others or self.points_are}"
            first = [f"{AGE} {points_are}"]
            if single is not None:
                first = [self.new_says if new else f"{CANT_TELL}{why}"]
                stopped = [self.left_stopped] if after.running is False else []
                first += [self.untried_says, points_are, *stopped]
            if new and not single[1]:
                first.append(IN_AUTO if auto else BY_TRIGGER)
            loud = [text for text in self._doubts if text.startswith(CAREFUL)]
            doubts = [text for text in self._doubts if text not in loud]
            notes = [*loud, *first, *doubts, *left_out, *moments]
            if before.timebase.mode == "roll":
                notes.append("The scope is in roll mode, where time 0 isn't a trigger.")
            if before.acquisition.mode == "average":
                notes.append(
                    "How many acquisitions the average has so far isn't known."
                )
            numbers = {ch: _numbers(wf) for ch, wf in waves.items()}
            notes += in_words(numbers)
            warnings = [
                f"{ch} has {n.clipped} points at the edge of the range that the screen's"
                " points have, or with nothing recorded"
                for ch, n in numbers.items()
                if n.clipped
            ]
            warnings += [
                f"{ch} has {empty} points with nothing recorded"
                for ch, wf in waves.items()
                if (empty := int(empty_codes(wf).sum()))
            ]
            settings = {
                "timebase": before.timebase.model_dump(exclude={"sample_rate_hz"}),
                "trigger": before.trigger.model_dump(),
                "acquisition": before.acquisition.model_dump(),
            }
            doubts = {}
            if any(own) and not new:  # for whoever reads a part of it
                doubts["doubts"] = (
                    first[:1] if single is None else [first[0], points_are]
                )
            identity = ctx.unit.identity
            assert identity is not None
            ctx.check_cancelled()
            record = stage.publish(
                unit=ctx.unit.name,
                model=identity.row.idn_model,
                firmware=identity.firmware,
                taken_wall=taken,
                session_public_id=session,
                label=by,
                bracket=None,
                stimulus=None,
                numacq=None,
                averages=before.acquisition.averages,
                settings=settings | doubts,
                notes=notes,
                warnings=warnings,
            )
        return ScreenOut(
            capture_id=record.id,
            recording="new" if new else "not known",
            trigger=_BY[by],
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
    ) -> tuple[Waveform, bytes]:
        """One channel's points, staged, and as they came. A second try if its numbers
        changed meanwhile."""
        try:
            raw = self.waveform_read(ctx, ch, width=self.bytes_a_point)
        except Turned:
            raw = self.waveform_read(ctx, ch, width=self.bytes_a_point)
        channel = now.channels[ch].model_dump(exclude={"unit", "inverted"})
        if self.sample_meaning(raw).unit == "V":
            channel["volts_per_div"] = channel.pop("scale_per_div")
            channel["offset_v"] = channel.pop("offset")
        if self.sample_meaning(raw).inverted is None:
            channel["inverted"] = None  # a window says so, too
        kept = {"points": "own" if self.own_points(raw) else "screen"} | channel
        wave = self.to_waveform(raw)  # which can find something to doubt
        if self._doubts:  # so that whoever reads a part of it knows them, too
            kept["doubts"] = list(self._doubts)
        return self.keep_channel(stage, raw, wave, kept), raw.codes

    def _moments(
        self, before: ScreenStatus, after: ScreenStatus, channels: int
    ) -> list[str]:
        """Why the channels may not show one moment. Nothing shows that they do."""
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
                " settings here are those from before."
            )
        words = listed(dict.fromkeys(str(s.scope_says) for s in (before, after)))
        if before.running or after.running:
            said.append(f"The scope ran while it was read (it said {words}).")
        elif None in (before.running, after.running):
            said.append("Whether the scope ran while it was read couldn't be read.")
        if channels > 1:
            said.append(
                "The channels were read one after another, so they may show different"
                " moments."
            )
        return said


_BY = {
    "triggered": "trigger or Force key",
    "forced": "forced by Beamfind",
    "new": "not known",
    "reused": "not known",
}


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
