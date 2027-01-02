"""Analog scopes that a program can read and set, such as Tektronix's 2465B: ``AnalogScope``.

Such a scope has no recording and no picture to give. It gives its settings, its cursors'
reading, its counter's, and the results of measurements that it makes itself.

- **A number says what it is, or that nobody knows.** The scope gives bare numbers, and a
  knob out of its detent makes a ratio of what was volts or seconds. A family works out
  the unit from the settings, and gives none where they don't fit the number (``Value``).
  A number that stands for a failure is never a value.
- **A measurement changes the scope's settings.** ``measure`` puts them back and reads the
  whole setup again to see that it's as before. What isn't, it names.
- **The 50-ohm input** takes far less voltage, and loads the circuit. So only ``impedance`` in
  ``configure`` switches it on, with the highest voltage there. A coupling alone never
  switches it, and a restore only off.
- **Setups** are kept on the lab machine as the scope's own text (``SetupScope``). A family
  puts one back setting by setting, and sends only what differs.

A family gives the hooks. It reads the setup as text once for each call, so that all that a
result says is from one moment.
"""

from abc import ABCMeta, abstractmethod
from collections.abc import Callable, Iterable
from typing import Literal

import anyio
from pydantic import BaseModel, Field, PrivateAttr, StrictBool, model_validator

from beamfind.catalog.model import Form
from beamfind.effects import Effect
from beamfind.instruments.base import (
    CallContext,
    Shown,
    ToolError,
    ToolInput,
    ToolResult,
    check_kept,
    equipment_class,
    tool,
)
from beamfind.scope.base import ImpedanceIn, unchanged
from beamfind.scope.kept import SetupInfo, SetupScope
from beamfind.stores import StoreRefused
from beamfind.workers import SequenceContext

Channel = Literal["CH1", "CH2", "CH3", "CH4"]
What = Literal["frequency", "volts", "width", "rise", "fall", "time"]
CursorMode = Literal["time", "frequency", "volts", "off"]

# Builder's numbers: a call that reads the setup and a few answers, one that also sets, one
# that puts a whole setup back, and a measurement at its slowest with its way back.
READ_S = 60.0
SET_S = 120.0
RESTORE_S = 240.0
MEASURE_S = 300.0


class Value(BaseModel):
    """One number that the scope gave."""

    name: str
    value: float | None = Field(description="null if the scope couldn't measure it")
    unit: str | None = Field(
        description="null if what the number is in isn't known. Then ask the user"
    )
    problem: str | None = Field(default=None, description="Why there's no value")


def _shown(values: Iterable[Value | None]) -> list[Shown]:
    """Why there's no value can quote the scope's answer, so it's left out."""
    return [
        Shown(v.name, v.value, v.unit, text="no reading" if v.value is None else None)
        for v in values
        if v
    ]


class AnalogChannel(BaseModel):
    """A channel as the scope gives it. null is unread, or not on this channel."""

    shown: bool | None
    volts_per_div: float | None = Field(description="The probe included")
    calibrated: bool | None = Field(
        description="false: its VAR knob is turned, so volts_per_div isn't right"
    )
    position_div: float | None
    coupling: Literal["ac", "dc", "gnd"] | None
    impedance: Literal["1Mohm", "50ohm"] | None


class AnalogSweeps(BaseModel):
    shown: Literal["a", "b", "a_and_b", "xy"] | None
    a_seconds_per_div: float | None
    b_seconds_per_div: float | None
    calibrated: bool | None = Field(
        description="false: the A sweep's VAR knob is turned, so a_seconds_per_div isn't one"
        " of its steps"
    )
    magnified: bool | None = Field(description="Ten times faster than set")
    position_div: float | None
    b_delay_div: float | None


class AnalogTrigger(BaseModel):
    mode: str | None
    source: str | None
    coupling: str | None
    slope: Literal["rising", "falling"] | None
    level: float | None = Field(
        description="In volts, or a bare number with the line as its source"
    )


class Cursors(BaseModel):
    """The cursors that are on, and their reading."""

    mode: CursorMode | None
    reference_div: float | None = None
    delta_div: float | None = None
    reading: Value | None = None
    of: str | None = Field(default=None, description="Whose volts these are")


class AnalogStatus(ToolResult):
    """The scope's settings, all from one moment, then its lights and readings."""

    _generation: int = PrivateAttr()
    model: str
    firmware: str
    health: str
    channels: dict[Channel, AnalogChannel]
    sum_shown: bool | None
    ch2_inverted: bool | None
    bandwidth_limited: bool | None
    sweeps: AnalogSweeps
    a_trigger: AnalogTrigger
    b_trigger: AnalogTrigger
    holdoff: float | None = Field(description="0, the shortest, to 10")
    triggered: bool | None
    single_ready: bool | None
    cursors: Cursors
    counter: str | None = Field(
        description="off, frequency, period or total, or the scope's own word for another"
    )
    readout: str | None = Field(
        description="What's text in the screen's top row, without the cursors' digits"
    )
    saved_setup_id: str | None = None
    outputs: list[str]
    notices: list[str]


class StatusArgs(ToolInput):
    pass


class ReadArgs(ToolInput):
    what: Literal["cursors", "counter"]


class ReadingOut(ToolResult):
    """What the scope gave."""

    cursors: Cursors | None = None
    counter: Value | None = None

    def to_show(self) -> list[Shown]:
        return _shown([self.counter, self.cursors and self.cursors.reading])


class MeasureArgs(ToolInput):
    what: What
    slow: StrictBool = Field(
        default=False,
        description="Look for signals down to 10 Hz, not 50. It can take a minute and a half",
    )
    put_back: StrictBool = Field(
        default=True, description="false leaves the scope as the measurement set it"
    )


class Left(BaseModel):
    """A setting that isn't as it was."""

    setting: str
    was: str
    now: str


class MeasureOut(ToolResult):
    channel: str = Field(description="The channel it measured: the first one shown")
    values: list[Value]
    took_s: float
    settings_back: bool | None = Field(
        description="Whether every setting reads as before. null: they were left as they are,"
        " or couldn't be read"
    )
    left: list[Left] = Field(default_factory=list)

    def to_show(self) -> list[Shown]:
        return _shown(self.values)


class CursorsArgs(ToolInput):
    mode: CursorMode
    reference_div: float | None = Field(
        default=None,
        allow_inf_nan=False,
        description="time and frequency: from the left edge. volts: from the center, up is"
        " positive",
    )
    delta_div: float | None = Field(
        default=None, allow_inf_nan=False, description="From the first cursor"
    )

    @model_validator(mode="after")
    def _both(self) -> CursorsArgs:
        given = [v for v in (self.reference_div, self.delta_div) if v is not None]
        if len(given) == 1 or (given and self.mode == "off"):
            raise ValueError(
                "give reference_div and delta_div together, and neither with off"
            )
        return self


class AnalogChannelIn(ImpedanceIn):
    shown: StrictBool | None = None
    volts_per_div: float | None = Field(
        default=None, gt=0, allow_inf_nan=False, description="The probe included"
    )
    calibrated: Literal[True] | None = Field(
        default=None, description="Sets the VAR knob's part back to calibrated"
    )
    position_div: float | None = Field(default=None, ge=-11, le=11)
    coupling: Literal["ac", "dc", "gnd"] | None = None


class AnalogSweepsIn(ToolInput):
    shown: Literal["a", "b", "a_and_b", "xy"] | None = None
    a_seconds_per_div: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    b_seconds_per_div: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    magnified: StrictBool | None = None
    position_div: float | None = Field(default=None, allow_inf_nan=False)


class AnalogTriggerIn(ToolInput):
    mode: Literal["auto", "auto_level", "normal", "single"] | None = None
    source: Literal["CH1", "CH2", "CH3", "CH4", "line", "vertical"] | None = None
    coupling: Literal["dc", "ac", "hf_reject", "lf_reject", "noise_reject"] | None = (
        None
    )
    slope: Literal["rising", "falling"] | None = None
    level: float | None = Field(
        default=None,
        allow_inf_nan=False,
        description="Volts. auto_level then moves it again",
    )
    holdoff: float | None = Field(
        default=None, ge=0, le=10, description="0 is the shortest"
    )


class AnalogConfigureArgs(ToolInput):
    channels: dict[Channel, AnalogChannelIn] = Field(default_factory=dict)
    sum_shown: StrictBool | None = None
    ch2_inverted: StrictBool | None = None
    bandwidth_limited: StrictBool | None = None
    sweeps: AnalogSweepsIn = AnalogSweepsIn()
    a_trigger: AnalogTriggerIn = AnalogTriggerIn()
    counter: Literal["off", "frequency", "period", "total"] | None = Field(
        default=None,
        description="The scope's own counter, if it has one. It counts the A trigger, and"
        " the read tool gives its number",
    )


class Accepted(BaseModel):
    setting: str
    requested: bool | float | str
    accepted: bool | float | str | None = Field(
        description="As read back. null: unread"
    )


class AnalogConfigureOut(ToolResult):
    settings: list[Accepted]


class RestoreArgs(ToolInput):
    setup_id: str


class RestoreOut(ToolResult):
    restored: SetupInfo
    replaced: SetupInfo
    left: list[Left] = Field(
        description="What still differs from the saved setup, and why it does, in notes"
    )


@equipment_class
class AnalogScope(SetupScope, metaclass=ABCMeta):
    """See the module docstring."""

    instrument_label = "scope"
    sets_and_reads = frozenset({"measure"})
    display = "crt screen green"
    suggested_name = "scope"

    @classmethod
    def check_class(cls) -> None:
        check_kept(
            cls,
            AnalogScope,
            _ANALOG_LAYER,
            "the scope class's own policy, which a family doesn't change",
        )

    # Hooks. Each runs in a sequence.

    @abstractmethod
    def status_of(self, ctx: SequenceContext, setup: str) -> AnalogStatus:
        """Everything that ``status`` shows, from ``setup``, just read, and what the scope
        has to be asked for besides."""

    @abstractmethod
    def cursors_of(self, ctx: SequenceContext, setup: str) -> Cursors:
        """The cursors that are on and their reading, with its unit if it's sure."""

    @abstractmethod
    def counter_reading(self, ctx: SequenceContext, setup: str) -> Value:
        """The counter's next reading. ToolError if it's off or none comes."""

    @abstractmethod
    def measured_channel(self, setup: str) -> str:
        """The channel that a measurement would measure. ToolError if none can be."""

    @abstractmethod
    def measured(self, ctx: SequenceContext, what: What) -> list[Value]:
        """Have the scope measure, and wait for it."""

    @abstractmethod
    def slowest_signal(self, ctx: SequenceContext, *, slow: bool) -> None:
        """Set the lowest frequency that measurements look for, also if it's that already:
        a measurement is only a question to the worker, and this makes the call a write,
        with a lease."""

    @abstractmethod
    def put_back(
        self, ctx: SequenceContext, saved: str, *, brightness: bool
    ) -> list[Left]:
        """Send each setting that differs from ``saved``, by its own command, until none does
        or it doesn't help any more. What still differs. ``brightness``: that too, which is
        otherwise the user's."""

    @abstractmethod
    def place_cursors(
        self, ctx: SequenceContext, setup: str, args: CursorsArgs
    ) -> None:
        """Turn them on or off and place them. ``setup`` was just read."""

    @abstractmethod
    def change(self, ctx: SequenceContext, args: AnalogConfigureArgs) -> list[Accepted]:
        """Send what ``args`` has, and read it back."""

    @abstractmethod
    def check_change(self, args: AnalogConfigureArgs) -> None:
        """Refuse what the scope can't have, before anything is sent. No I/O."""

    # What the class holds to

    def before_write(self, ctx: SequenceContext, form: Form) -> None:
        self._prepare_write(ctx)
        self._forget_readings(ctx)

    def snapshot(self, ctx: SequenceContext) -> dict:
        status = self.status_of(ctx, self.setup_text(ctx))
        return self._compact(status)

    def _compact(self, status: AnalogStatus) -> dict:
        return {
            "observed_at": self.services.wall(),
            "enabled_channels": {ch: c.shown for ch, c in status.channels.items()},
            "at_50_ohms": [
                ch for ch, c in status.channels.items() if c.impedance == "50ohm"
            ],
            "triggered": status.triggered,
        }

    # The tools

    async def _run[T](
        self,
        call: CallContext,
        label: str,
        deadline_s: float,
        fn: Callable[[SequenceContext], T],
        *,
        writes: bool,
    ) -> T:
        def body(ctx: SequenceContext) -> T:
            if not writes:
                return fn(ctx)
            with ctx.report_writes_on_error():
                return fn(ctx)

        return await self.sequence_call(
            call, body, label=label, deadline_s=deadline_s, writes=writes
        )

    @tool(name="status", title="Scope status", effect=Effect.PASSIVE)
    async def status(self, call: CallContext, args: StatusArgs) -> AnalogStatus:
        """Read the scope's settings, lights, cursors and readout, and change nothing. It
        takes about 10 s.
        An input at 50 ohms takes 5 V rms and no more, and loads the circuit: tell the user
        before anything is connected to it. calibrated false means that a VAR knob is
        turned: don't work out volts or seconds from the divisions then. A unit of null isn't
        known. The scope has no recording or picture: ask the user what the trace looks
        like. outputs are always on, and no command switches them."""

        def read(ctx: SequenceContext) -> AnalogStatus:
            status = self.status_of(ctx, self.setup_text(ctx))
            ctx.unit.snapshot = self._compact(status)
            ctx.unit.snapshot_at = ctx.unit.snapshot["observed_at"]
            return status

        result = await self._run(call, "status", READ_S, read, writes=False)
        result.saved_setup_id = await self._saved_setup(call, result.notices)
        return result

    @tool(name="read", title="Read cursors or counter", effect=Effect.PASSIVE)
    async def read(self, call: CallContext, args: ReadArgs) -> ReadingOut:
        """Read the cursors that the user or the cursors tool placed, or the counter if it's
        on, and change no setting. Cursors measure only what they were placed on: ask the
        user whether they still are, since a changed scale or position moves the trace
        and not them. Volts are those of the channel named. unit null means that the number
        can't be told from a ratio: don't use it as volts or seconds. The counter gives
        each reading once, and needs a triggered signal: without one the call ends after
        10 s. A reading that waited from before its function changed is thrown away."""

        def take(ctx: SequenceContext) -> ReadingOut:
            setup = self.setup_text(ctx)
            if args.what == "counter":
                return ReadingOut(counter=self.counter_reading(ctx, setup))
            cursors = self.cursors_of(ctx, setup)
            if cursors.mode == "off":
                raise ToolError(
                    "no cursors are on, so there's nothing to read",
                    unit=self.unit.name,
                    next_step=f"place them with {self.unit.name}_cursors, or ask the user to",
                )
            return ReadingOut(cursors=cursors)

        return await self._run(call, "read", READ_S, take, writes=False)

    @tool(name="measure", title="Have the scope measure", effect=Effect.CONFIGURE)
    async def measure(self, call: CallContext, args: MeasureArgs) -> MeasureOut:
        """Have the scope make one of its own measurements on the first channel shown, CH1 or
        CH2: frequency (and period), volts (peak to peak, average, highest, lowest), width
        (high and low, with percent), rise, fall, or time between the two places that the
        scope's own setup names.
        It needs a repeating signal of at least 60 mV peak to peak times the probe's factor,
        and DC coupling for the average and the peaks.
        The scope rescales itself for it. Beamfind then puts every setting back, reads them
        all again and says whether they're as before (settings_back). That takes 15 to 30 s in
        all, or up to two minutes with slow. Meanwhile the scope answers nothing else, its
        screen changes, and everything else on its GPIB bus waits, a supply's turn-off too,
        or with slow may give up, so tell the user before.
        Nobody should touch the panel meanwhile: the scope then refuses to be put back, and a
        note says how to do it afterwards.
        Judge each value by itself: one without a signal or out of range has a problem and no
        value, also beside others that look right."""

        def take(ctx: SequenceContext) -> MeasureOut:
            return self._measure(ctx, args)

        return await self._run(call, "measure", MEASURE_S, take, writes=True)

    def _measure(self, ctx: SequenceContext, args: MeasureArgs) -> MeasureOut:
        before = self.setup_text(ctx)
        channel = self.measured_channel(before)
        # The question itself changes settings, so what a first write needs comes here.
        self._prepare_write(ctx, before)
        left: list[Left] | None = None
        try:
            self.slowest_signal(ctx, slow=args.slow)
            self._check_held(ctx)
            began = ctx.clock()
            values = self.measured(ctx, args.what)
            took = ctx.clock() - began
        except BaseException:
            self._forget_readings(ctx)
            if args.put_back and (left := self._back(ctx, before)):
                still = ", ".join(f"{e.setting} ({e.now}, was {e.was})" for e in left)
                ctx.note(
                    f"These settings aren't as they were before the call: {still}."
                )
                ctx.note(self._way_back(ctx, before))
            raise
        self._forget_readings(ctx)
        if args.put_back:
            left = self._back(ctx, before)
            if left:
                ctx.note(self._way_back(ctx, before))
        return MeasureOut(
            channel=channel,
            values=values,
            took_s=round(took, 1),
            settings_back=None if left is None else not left,
            left=left or [],
        )

    def _back(self, ctx: SequenceContext, before: str) -> list[Left] | None:
        """The settings from before a measurement, also for a caller who has gone. If that
        can't be done, they're kept, and a note says where."""
        left = None
        try:
            with ctx.cleanup():
                left = self.put_back(ctx, before, brightness=True)
        finally:
            if left is None:
                ctx.note(
                    "The scope's settings weren't put back after the measurement, or it isn't"
                    f" known. {self._way_back(ctx, before)}"
                )
        return left

    def _way_back(self, ctx: SequenceContext, before: str) -> str:
        """Keep the settings from before a measurement, and say how they come back."""
        try:
            kept = self._save_setup(ctx, "asked for", before)
        except (StoreRefused, OSError) as error:
            return f"The settings from before it couldn't be kept either ({error})."
        return (
            f"The settings from before it are in setup {kept.id}. A knob that's turned"
            " meanwhile keeps the scope from taking them, so once nobody touches the panel,"
            f" {self.unit.name}_setup_restore with that id puts them back, but for the"
            " brightness."
        )

    @tool(name="cursors", title="Place the scope's cursors", effect=Effect.CONFIGURE)
    async def cursors(self, call: CallContext, args: CursorsArgs) -> ReadingOut:
        """Turn on the cursors for time, frequency (one over the time between them) or volts,
        place them in divisions, and read them. off turns them off. Left out, the places stay
        as they are. Time cursors go from -0.05 to 9.95 divisions from the left edge, volts
        cursors 4 up and down from the center, and the second one has to be in there too. Time
        and frequency need one sweep shown alone, not both.
        You can't see the trace: ask the user where it crosses, or whether the cursors stand
        right. This replaces the cursors that the user had on."""

        def place(ctx: SequenceContext) -> ReadingOut:
            self.place_cursors(ctx, self.setup_text(ctx), args)
            return ReadingOut(cursors=self.cursors_of(ctx, self.setup_text(ctx)))

        return await self._run(call, "cursors", SET_S, place, writes=True)

    @tool(name="configure", title="Configure the scope", effect=Effect.CONFIGURE)
    async def configure(
        self, call: CallContext, args: AnalogConfigureArgs
    ) -> AnalogConfigureOut:
        """Change the scope's settings, and read back what it made of them. Compare requested
        with accepted: volts and seconds per division go up to the next step, and the A
        sweep takes the B sweep with it. Only impedance switches an input's 50 ohms, on or
        off, and at 50 ohms the coupling is dc. Too much voltage there makes the scope ground
        the input (event 753): have the source turned off first, then set the input again.
        The counter ends any other function of its option, such as a delay by events, and has
        the B sweep run after the delay. Nobody should turn a knob during the call.
        The first change in a lease saves the setup."""
        self.check_change(args)

        def set_all(ctx: SequenceContext) -> AnalogConfigureOut:
            return AnalogConfigureOut(settings=self.change(ctx, args))

        if not args.model_dump(exclude_defaults=True):
            return AnalogConfigureOut(settings=[])
        return await self._run(call, "configure", SET_S, set_all, writes=True)

    @tool(
        name="setup_restore",
        title="Restore a saved scope setup",
        effect=Effect.CONFIGURE,
    )
    async def setup_restore(self, call: CallContext, args: RestoreArgs) -> RestoreOut:
        """Put back a setup that was saved automatically or with the snapshot tool. The one it
        replaces is saved first. Only settings that differ are sent, each by its own
        command, and then all are read again. left names what still differs: settings that
        Beamfind has no command for, an input that was saved at 50 ohms, which it never
        switches on, and what the scope didn't take. An input at 50 ohms that was saved at 1
        megohm goes back to that. The brightness stays as the user has it."""
        unit = self.unit.name
        try:
            record, text = await anyio.to_thread.run_sync(
                self.setups.get, args.setup_id, limiter=call.app.disk_read_limiter
            )
        except (StoreRefused, OSError) as error:
            raise ToolError(
                f"couldn't read setup {args.setup_id} ({error}); nothing was sent",
                unit=unit,
                next_step=f"{unit}_setup_list lists the setups kept",
            ) from error
        if record.unit != unit:
            raise ToolError(
                f"setup {record.id} was kept from {record.unit}, not {unit}; nothing was"
                " sent",
                unit=unit,
                next_step=f"{unit}_setup_list lists {unit}'s setups",
            )

        def restore(ctx: SequenceContext) -> RestoreOut:
            self._check_origin(record, ctx.unit.identity)
            now = self.setup_text(ctx)
            try:
                replaced = self._save_setup(ctx, "asked for", now)
            except (StoreRefused, OSError) as error:
                raise ToolError(
                    f"couldn't keep the setup that this replaces ({error});"
                    f" {unchanged(ctx)}",
                    unit=unit,
                    next_step="check the state directory's disk, then call again",
                ) from error
            self._prepare_write(ctx, now)
            left = self.put_back(ctx, text, brightness=False)
            return RestoreOut(
                restored=SetupInfo.of(record),
                replaced=SetupInfo.of(replaced),
                left=left,
            )

        return await self._run(call, "setup_restore", RESTORE_S, restore, writes=True)


_ANALOG_LAYER = (
    "status",
    "read",
    "measure",
    "_measure",
    "_back",
    "cursors",
    "configure",
    "setup_restore",
    "before_write",
    "setups",
    "_prepare_write",
    "_save_setup",
    "setup_snapshot",
    "setup_list",
)
