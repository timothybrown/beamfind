"""A digital scope with a generator inside, which Beamfind reads and switches off, and
never turns on: ``GeneratorScope``.

The outputs are the generator's, so all that ``SwitchedOutputs`` does holds for them, on the
scope's own connection. A stop can't wait for a recording. So while one of the scope's own
calls runs, each command and each 0.1 s of a wait first look whether a turn-off is waiting,
and then the call ends there. Only an answer that's under way is waited for.

After a lost answer nothing goes out but a turn-off, on a new connection, until the outputs
have read off, as with every instrument that has outputs."""

import time
from collections.abc import Callable
from typing import ClassVar

from beamfind.catalog.scpi import ParsedCommand
from beamfind.config import UnitConfig
from beamfind.effects import Effect
from beamfind.generator.types import OutputOffArgs
from beamfind.instruments.base import (
    CallContext,
    Driver,
    SafeReport,
    ToolError,
    equipment_class,
    live_in,
    tool,
)
from beamfind.output.switched import TURN_OFF_S, SwitchedOutputs
from beamfind.scope.base import ArmPermit
from beamfind.scope.driver import ScopeStatus
from beamfind.scope.events import EventScope
from beamfind.scope.uncounted import UncountedScope
from beamfind.service_timer import TimerHooks
from beamfind.workers import SequenceContext, TurnOffFirst

STEP_S = 0.1  # between two looks for a waiting turn-off
# untested: ds1000z-generator
# untested: dho800-generator
UNCHECKED = (
    "Nobody has checked on a real scope that this ends the generator's signal. Look at the"
    " scope too."
)
GAVE_WAY = "a turn-off was waiting, so this call ended before it was through"


class _Commands(list):
    """What ``optional_io`` keeps of a call: each command, just before it goes out. A write
    first passes ``check``, as ``before_write`` does it on other scopes."""

    def __init__(self, check: Callable[[], None]) -> None:
        super().__init__()
        self.check = check

    def append(self, command: tuple[str, dict | None]) -> None:
        if not command[0].endswith("?"):
            self.check()
        super().append(command)


@equipment_class
class GeneratorScope(SwitchedOutputs, UncountedScope):
    """See the module docstring. A family names its outputs (``switched``), says how each is
    read and switched off, and what the generator is (``generator_is``)."""

    output_bearing = True
    quarantine_exit = "safe"
    turn_off_suffix = "gen_output_off"
    turns_on = False
    over_network = True  # shown by tests/test_behind_adapter.py
    short_sends = True
    takes_no_limits = "Beamfind only reads its generator and switches it off"
    # It runs before every OFF, too, and mustn't refuse one. For the scope's own writes
    # ``in_sequence`` does what other scopes do there.
    before_write = Driver.before_write
    generator_is: ClassVar[str]
    # The scope's own call that runs now, if one does.
    _giving_way: SequenceContext | None = None

    def __init__(
        self, unit: UnitConfig, *, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        super().__init__(unit, sleep=sleep)
        self._sleep, self.sleep = self.sleep, self._wait

    def _wait(self, seconds: float) -> None:
        ctx, end = self._giving_way, seconds
        while ctx is not None and end > STEP_S:
            ctx.check_cancelled()
            if ctx.turn_off_waiting:
                raise TurnOffFirst(GAVE_WAY)
            self._sleep(STEP_S)
            end -= STEP_S
        self._sleep(max(end, 0.0))

    def in_sequence[T](
        self,
        ctx: SequenceContext,
        fn: Callable[[SequenceContext], T],
        *,
        writes: bool,
        arm_permit: ArmPermit | None = None,
    ) -> T:
        """One of the scope's own calls, which gives way to a turn-off. If it had sent
        nothing by then, an arm from before still stands."""
        self._giving_way, armed = ctx, self._armed

        def check() -> None:
            self._check_held(ctx)
            if isinstance(ctx.unit.snapshot, dict):  # the scope's view of before
                kept = {k: v for k, v in ctx.unit.snapshot.items() if k != "scope"}
                ctx.unit.snapshot = kept

        try:
            with ctx.optional_io(_Commands(check)):
                return super().in_sequence(
                    ctx, fn, writes=writes, arm_permit=arm_permit
                )
        except TurnOffFirst:
            if not ctx.wrote:
                self._armed = armed
            raise self._gave_way(ctx) from None
        finally:
            self._giving_way = None

    def _gave_way(self, ctx: SequenceContext) -> ToolError:
        ctx.skip_error_collection()
        unit = self.unit.name
        return ToolError(
            GAVE_WAY,
            unit=unit,
            next_step=f"check {unit}_status: the scope may still wait for its"
            " trigger, or have only some of the settings",
        )

    def before_query(self, ctx: SequenceContext, parsed: ParsedCommand) -> None:
        """What's asked before a direct question gives way too, and so does that one."""
        try:
            with ctx.optional_io([]):
                super().before_query(ctx, parsed)
            if ctx.turn_off_waiting:
                raise TurnOffFirst(GAVE_WAY)
        except TurnOffFirst:
            raise self._gave_way(ctx) from None

    def service_timer(self) -> TimerHooks:
        """No turn-on ever sets the timer. It goes on with a stop over a network that
        didn't read off (``stop_asked``)."""
        return self._timer_hooks()

    def end_write(self, ctx: SequenceContext) -> None:
        """A scope has no remote mode to leave."""

    def collect_errors(self, ctx: SequenceContext) -> list[str]:
        """The scope's errors, unless a turn-off waits. The next call reads them then."""
        return [] if ctx.turn_off_waiting else super().collect_errors(ctx)

    def _turn_off(self, ctx: SequenceContext, *args, **options) -> SafeReport:
        """The scope's errors are left for its next call: a link that's lost over them
        would leave a verified off unknown."""
        try:
            report = super()._turn_off(ctx, *args, **options)
        finally:
            ctx.skip_error_collection()
        if ctx.unit.identity is not None and ctx.unit.identity.unconfirmed:
            ctx.note(UNCHECKED)
        return report

    # What the status shows

    def _keep_view(self, ctx: SequenceContext, view: dict) -> None:
        """Beside the outputs' readings, which stay what they were."""
        if ctx.unit.snapshot is None:
            self._record(ctx, {}, whole=True)
        ctx.unit.snapshot = {**ctx.unit.snapshot, "scope": view}

    def _status_call(self, ctx: SequenceContext) -> ScopeStatus:
        self._read_outputs(ctx)
        shown = {name: live_in(ctx.unit.snapshot, name) for name in self.switched}
        result = super()._status_call(ctx)
        off = f"{self.unit.name}_{self.turn_off_suffix}"
        states = ", ".join(f"{name} is {live}" for name, live in shown.items())
        result.outputs.insert(
            0,
            f"{self.generator_is} {states}. {off} switches it off, and Beamfind can't"
            " turn it on.",
        )
        for name, live in shown.items():
            if live == "unknown" and (why := self.unknown_because(name)):
                result.notices.append(why)
        return result

    @tool(
        name="gen_output_off",
        title="Turn off the scope's generator",
        effect=Effect.CONFIGURE,
    )
    async def gen_output_off(
        self, call: CallContext, args: OutputOffArgs
    ) -> SafeReport:
        """Ask the generator inside the scope to turn off its outputs, and check whether
        each reads off. Omit channels to stop all of them. This jumps the queue without
        asking, ends a recording that's under way, and works past leases, a restart and
        faults. Check each reading for off, on or unknown."""
        return await self.own_stop(
            call,
            args.channels,
            self.switched,
            self._stop_asked_for,
            deadline_s=TURN_OFF_S,
        )


@equipment_class
class GeneratorEventScope(GeneratorScope, EventScope):
    """One that marks its triggers, too."""
