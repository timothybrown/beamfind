"""A scope that doesn't count its records, but keeps marks (``EventScope``), such as
Keysight's InfiniiVision scopes.

A mark says that something happened since it was last read: a trigger came, the scope was
started, a key was pressed. Reading it clears it. So nothing has to be forced and compared
as on other uncounted scopes. Beamfind stops the scope, empties the marks, sends a Single
and reads them again until the scope has stopped.

**A recording is new** if all of these hold. Else the result gives the points and says which
one doesn't.

- A trigger came after the marks were emptied. Or Beamfind forced one while the scope was
  armed, and it then stopped by itself. A scope may not mark a forced one.
- No key was pressed between the last look that found it running and the stop. A Run and a
  Stop at the panel while a Single waits leave no other trace, since the scope never went from
  stopped to running. A key before that look can't have been that Stop, so it doesn't count,
  whatever it was. Which key it was, no mark says.
- It hasn't started again, or triggered a second time, until its points were read.
- Its settings are the same as before the Single.
- Its points fill the screen, with none missing. A Stop after the trigger leaves a part.
"""

import dataclasses
from abc import abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field

from beamfind.effects import Effect
from beamfind.instruments.base import (
    CallContext,
    ToolError,
    check_hooks,
    check_kept,
    equipment_class,
    equipment_type,
    own_methods,
    tool,
)
from beamfind.scope.types import Channel
from beamfind.scope.uncounted import (
    FOLLOWS_S,
    RAN_ON,
    ArmIn,
    ArmOut,
    ScreenIn,
    ScreenOut,
    ScreenStatus,
    UncountedScope,
    _Reference,
)
from beamfind.scope.waveform import Waveform
from beamfind.workers import SequenceContext

POLL_S = 0.1
NEW = (
    "This is a new recording: the scope was stopped and its marks were empty before"
    " Beamfind's Single, and since then they show this one alone."
)
UNTRIED = (
    "Nobody has tried on a real one yet whether these marks can be relied on. They're as the"
    " scope's manual has them. If something's off, please tell us at"
    " github.com/timothybrown/beamfind/issues."
)

PRESSED = (
    "a key was pressed at the scope after Beamfind last saw it running, so a Run and a Stop"
    " there can't be ruled out."
)
NOT_READY = (
    "The scope didn't show that it's ready for a trigger, so it may miss an event that comes"
    " right now."
)


@dataclass
class Marks:
    """What happened since the scope's marks were last read."""

    started: bool = False  # it went from stopped to running, for a Single too
    armed: bool = False  # it's ready for a trigger: the part before it is full
    triggered: bool = False
    key: bool = False  # somebody pressed a key at the panel


@dataclass
class _Seen:
    """What the marks have shown since they were emptied. Reading clears them on the scope,
    so an arm keeps this one object to its end."""

    began: float = 0.0  # when Beamfind first looked, right after its Single
    started: bool = False
    armed: bool = False
    ran: bool = False  # the scope was seen running
    triggered_at: float | None = None
    key: bool = False  # since the last look that found the scope running
    forced: bool = False  # by Beamfind, while it was armed
    halted: bool = False  # by Beamfind, since it didn't stop by itself
    again: bool = False
    whole: bool = False

    def add(self, marks: Marks, now: float) -> None:
        self.again |= marks.started and self.started
        # A Single pressed while this one fills shows in nothing else.
        self.again |= marks.triggered and self.triggered_at is not None
        self.started |= marks.started
        self.armed |= marks.armed
        self.key |= marks.key
        if marks.triggered and self.triggered_at is None:
            self.triggered_at = now


@dataclass(frozen=True)
class _Awaited(_Reference):
    seen: _Seen = field(default_factory=_Seen)


@equipment_class
class EventScope(UncountedScope):
    """See the module docstring. A family gives ``read_marks``, beside the hooks of
    ``UncountedScope``."""

    new_says = NEW
    untried_says = UNTRIED

    @classmethod
    def check_class(cls) -> None:
        check_kept(
            cls,
            equipment_type(cls),
            {*own_methods(EventScope)} - {"read_marks"},
            "the scope class's own policy, which a family doesn't change",
        )
        check_hooks(cls, EventScope, {"read_marks"})

    @abstractmethod
    def read_marks(self, ctx: SequenceContext, marks: Marks) -> None:
        """Read every mark, which clears it on the scope, and set each in ``marks`` as soon
        as it's read: a turn-off that waits can end this between two of them. ``armed``
        comes before ``triggered``, or a trigger between the two would look like a scope
        that still waits. An answer in no known form is ``ctx.poison``. Nothing else may
        read them."""

    def _add_marks(self, ctx: SequenceContext, seen: _Seen) -> Marks:
        marks = Marks()
        try:
            self.read_marks(ctx, marks)
        finally:
            seen.add(marks, ctx.clock())
        return marks

    def _look(self, ctx: SequenceContext, seen: _Seen) -> bool:
        """Read the marks, and whether the scope still runs. If it doesn't, the marks once
        more, for what came between the two. Its state can be late, so for a while a
        "stopped" may be the one from before the Single, and counts only once it was seen
        running."""
        self._add_marks(ctx, seen)
        if self.poll_running(ctx):
            seen.ran, seen.key = True, False
            return True
        self._add_marks(ctx, seen)
        return not (seen.ran or ctx.clock() >= seen.began + FOLLOWS_S)

    def _reference(
        self, ctx: SequenceContext, asked: list[Channel] | None, session: str
    ) -> _Awaited:
        """Stop the scope and empty its marks. Nothing is forced."""
        new = self._asked_for(ctx, asked, session)
        self._armed = None
        self._halt(ctx)
        self.read_marks(ctx, Marks())
        return _Awaited(
            **{f.name: getattr(new, f.name) for f in dataclasses.fields(new)}
        )

    def _started(self, ctx: SequenceContext, new: _Awaited) -> bool:
        """After the Single, wait until the scope is armed or has stopped again. Whether it
        runs."""
        seen = new.seen
        seen.began = ctx.clock()
        end = seen.began + new.before_s + FOLLOWS_S
        while True:
            runs = self._look(ctx, seen)
            if (seen.started and seen.armed) or not runs or ctx.clock() >= end:
                return runs
            self.sleep(POLL_S)

    def _waits(self, ctx: SequenceContext, reference: _Awaited) -> bool:
        runs, seen = self._started(ctx, reference), reference.seen
        waits = runs and seen.triggered_at is None
        if waits and not seen.armed:
            ctx.note(NOT_READY)
        return waits

    def _triggers(
        self,
        ctx: SequenceContext,
        reference: _Awaited,
        timeout_s: float,
        if_no_trigger: str | None,
        *,
        stop: bool,
    ) -> bool:
        """Wait until the scope has stopped, for whatever reason: ``_judge`` has that. One
        that triggered in time still has to fill."""
        seen, fills = reference.seen, reference.after_s + FOLLOWS_S
        if stop:
            self._started(ctx, reference)
        end = ctx.clock() + timeout_s
        while self._look(ctx, seen):
            came = seen.triggered_at
            # What a force does isn't known while the state may still be an old one.
            last = max(end, seen.began + FOLLOWS_S if not seen.ran else 0.0)
            if ctx.clock() >= (last if came is None else max(last, came + fills)):
                break
            self.sleep(POLL_S)
        else:
            return False
        if seen.triggered_at is None and if_no_trigger == "force":
            seen.forced = seen.armed and seen.ran
            self._armed = None
            self.force(ctx)
            end = ctx.clock() + fills
            while (runs := self._look(ctx, seen)) and ctx.clock() < end:
                self.sleep(POLL_S)
            if runs:
                self.doubt(RAN_ON)
                seen.halted = True
                self._halt(ctx)
            return True
        if stop:
            self._halt(ctx)
        what, still = f"nothing triggered in {timeout_s:g} s", "still waits"
        step = "check the trigger's source and level, or ask for"
        step += ' if_no_trigger="force"'
        if seen.triggered_at is not None:
            what = "the scope triggered and ran on, as after Run is pressed at it"
            step = "take a new recording, and leave the scope's keys alone meanwhile"
            still = "still runs"
        raise ToolError(
            f"{what}. The scope {'is stopped' if stop else still}",
            unit=self.unit.name,
            next_step=step,
        )

    def _points_read(
        self,
        ctx: SequenceContext,
        reference: _Awaited,
        waves: Mapping[str, Waveform],
    ) -> None:
        import numpy as np

        seen, time = reference.seen, reference.status.timebase
        key = seen.key  # one since the stop changes nothing that the rest wouldn't show
        marks = self._add_marks(ctx, seen)
        seen.key = key
        seen.again |= marks.triggered  # a forced one may need no start
        screen_s = (time.seconds_per_div or 0.0) * self.capabilities.record_divisions
        seen.whole = all(
            wave.dt * (wave.codes.size + 1) >= 0.99 * screen_s
            and not np.isin(
                wave.codes, wave.provenance["settings"]["sentinel_codes"]
            ).any()
            for wave in waves.values()
        )

    def _judge(
        self,
        reference: _Awaited,
        points: dict[str, bytes],
        at_first: ScreenStatus,
        after: ScreenStatus,
    ) -> str | None:
        """As the module docstring has it."""
        seen = reference.seen
        if why := self._disturbed(reference, at_first, after):
            return why
        for holds, why in (
            (seen.started, "the scope never showed that it had started."),
            (not seen.halted, "it didn't stop by itself, so Beamfind stopped it."),
            (not seen.key, PRESSED),
            (not seen.again, "the scope was started again before it was read."),
            (
                seen.forced or seen.triggered_at is not None,
                "it stopped, and nothing shows that a trigger came.",
            ),
            (seen.whole, "a part of its points is missing."),
        ):
            if not holds:
                return why
        return None

    @tool(
        name="capture",
        title="Record with the scope",
        effect=Effect.CONFIGURE,
        always_load=True,
    )
    async def capture(self, call: CallContext, args: ScreenIn) -> ScreenOut:
        """Take one new recording and save it, or with record="on_screen" save what the
        scope holds now.
        A new one waits for one trigger with the settings that the scope has, up to
        timeout_s (10 s), and leaves the scope stopped. With if_no_trigger="force"
        Beamfind then triggers it. recording is "new" if the scope's own marks show that,
        else "not known": read the notes first. A key pressed at the scope meanwhile can
        make it "not known". For an event that you cause, use <instrument>_arm before it.
        It saves every channel that is on, or those named. The notes say if the points are
        the scope's own samples. Each channel's numbers are in the unit named beside them.
        For the shape of the signal, use capture_window, or capture_info with
        preview=true."""
        return await super().capture(call, args)

    @tool(name="arm", title="Arm the scope", effect=Effect.CONFIGURE)
    async def arm(self, call: CallContext, args: ArmIn) -> ArmOut:
        """Make the scope wait for one trigger, for an event that you cause next, such as
        a supply's turn-on. This returns once the scope is ready for it. Set the channels,
        the time and the trigger first. Then cause the event, and call
        <instrument>_fetch. Tell the user to leave the scope's keys alone until then: any
        key makes the recording "not known". A setting that's changed in between ends the
        arm."""
        return await super().arm(call, args)
